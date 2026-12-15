# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/focal.py — Focal mechanism storage and beachball rendering.

Focal mechanisms are stored in focal_mechanisms.json in the project folder
(CSS 3.0 has no native focal mechanism table).  Beachball plots are rendered
via ObsPy's beachball module using matplotlib's Agg backend (headless).
"""
import os
import json
import io

import numpy as np

from .. import theme


_FOCAL_FILE = "focal_mechanisms.json"


def load_focal_mechanisms(proj_path: str) -> dict:
    """Load focal_mechanisms.json from the project folder.  Mechanisms saved
    before focids existed get one here (stable: file order), written back on
    the next Save Project."""
    fpath = os.path.join(proj_path, _FOCAL_FILE)
    if not os.path.exists(fpath):
        return {"version": 1, "mechanisms": []}
    try:
        with open(fpath) as f:
            data = json.load(f)
    except Exception as exc:
        print(f"  focal load: {exc}")
        return {"version": 1, "mechanisms": []}
    mechs = data.get("mechanisms", [])
    nxt = max([int(m["focid"]) for m in mechs if m.get("focid") is not None] + [0]) + 1
    for m in mechs:
        if m.get("focid") is None:
            m["focid"] = nxt
            nxt += 1
    return data


# ── focid: one id per mechanism (an origin may have several) ────────────────
# Session additions live in state["focal_mechanisms"] and deletions in
# state["focal_deleted"] until Save Project writes focal_mechanisms.json.

def all_mechanisms() -> list:
    """Project-file mechanisms + unsaved session ones, minus pending deletes."""
    from .. import state as _st
    proj = _st._project[0]
    mechs = list(load_focal_mechanisms(proj.path).get("mechanisms", [])) if proj else []
    have = {m.get("focid") for m in mechs}
    mechs += [m for m in _st.state.get("focal_mechanisms") or []
              if m.get("focid") not in have]
    gone = _st.state.get("focal_deleted") or set()
    return [m for m in mechs if m.get("focid") not in gone]


def add_mechanisms(entries: list) -> list:
    """Give each new mechanism the next free focid and add it to the
    session list.  Returns the entries (now carrying focids)."""
    from .. import state as _st
    proj = _st._project[0]
    used = [m.get("focid") or 0 for m in
            (load_focal_mechanisms(proj.path).get("mechanisms", []) if proj else [])]
    used += [m.get("focid") or 0 for m in _st.state.get("focal_mechanisms") or []]
    used += list(_st.state.get("focal_deleted") or [])
    nxt = max(used + [0]) + 1
    sess = _st.state.setdefault("focal_mechanisms", [])
    for e in entries:
        e["focid"] = nxt
        nxt += 1
        sess.append(e)
    if entries and proj is not None:
        proj.dirty = True
    return entries


def fm_sources() -> dict:
    """Polarity provenance per arrival — {"arid": "auto" | "auto-analyst" |
    "analyst"} — saved values plus unsaved session changes."""
    from .. import state as _st
    proj = _st._project[0]
    out = dict(load_focal_mechanisms(proj.path).get("fm_source", {})) if proj else {}
    out.update(_st.state.get("fm_source") or {})
    return out


def set_fm_sources(sources: dict):
    """Record polarity provenance (written to focal_mechanisms.json on Save)."""
    from .. import state as _st
    _st.state.setdefault("fm_source", {}).update({str(k): v for k, v in sources.items()})
    if sources and _st._project[0] is not None:
        _st._project[0].dirty = True


def delete_mechanism(focid: int):
    """Remove one mechanism (applied to the project file on Save Project)."""
    from .. import state as _st
    sess = _st.state.setdefault("focal_mechanisms", [])
    sess[:] = [m for m in sess if m.get("focid") != focid]
    _st.state.setdefault("focal_deleted", set()).add(focid)
    if _st._project[0] is not None:
        _st._project[0].dirty = True


def save_focal_mechanisms(proj_path: str, data: dict):
    """Write focal_mechanisms.json to the project folder."""
    fpath = os.path.join(proj_path, _FOCAL_FILE)
    try:
        with open(fpath, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as exc:
        print(f"  focal save: {exc}")


def get_mechanism_for_orid(proj_path: str, orid: int) -> dict | None:
    """Return the focal mechanism dict for an orid, or None."""
    data = load_focal_mechanisms(proj_path)
    for m in data.get("mechanisms", []):
        if m.get("orid") == orid:
            return m
    return None


def import_focal_from_obspy(event, orid: int) -> list:
    """Extract ALL focal mechanisms from an ObsPy Event object.

    Returns a list of dicts ready for storage (one per usable mechanism —
    multi-contributor ISC events often carry several); empty list when
    none are available.
    """
    return [e for e in
            (_extract_fm(fm, orid) for fm in event.focal_mechanisms or [])
            if e is not None]


def fetch_usgs_mechanisms(lat: float, lon: float, t_epoch: float, orid: int,
                          timeout: int = 60):
    """Find the USGS ComCat event matching an origin (±30 s, 0.5°) and import
    its moment-tensor and focal-mechanism products.  Returns (mechanisms,
    comcat_event_id); ([], None) when there is no matching event."""
    import re as _re
    import urllib.request as _url
    from obspy import UTCDateTime, read_events
    from ..datasources.fdsn_client import make_fdsn_client
    t = UTCDateTime(t_epoch)
    try:
        cat = make_fdsn_client("USGS", timeout=timeout).get_events(
            starttime=t - 30, endtime=t + 30, latitude=lat, longitude=lon,
            maxradius=0.5)
    except Exception:
        return [], None                       # FDSN "no data" raises
    if not len(cat):
        return [], None
    ev = min(cat, key=lambda e: abs((e.preferred_origin() or e.origins[0]).time - t))
    m = _re.search(r'eventid=([^&]+)', str(ev.resource_id))
    if not m:
        return [], None
    eid = m.group(1)
    det = json.load(_url.urlopen("https://earthquake.usgs.gov/earthquakes/"
                                 f"feed/v1.0/detail/{eid}.geojson", timeout=timeout))
    prods = det.get('properties', {}).get('products', {})
    out = []
    for kind in ('moment-tensor', 'focal-mechanism'):
        for p in prods.get(kind, []):
            q = p.get('contents', {}).get('quakeml.xml', {}).get('url')
            if not q:
                continue
            for e in read_events(q):
                for entry in import_focal_from_obspy(e, orid):
                    entry.setdefault("auth", p.get('source', 'us'))
                    entry.setdefault("method", kind)
                    entry["comcat_id"] = eid
                    out.append(entry)
    return out, eid


def _extract_fm(fm, orid: int) -> dict | None:
    """One QuakeML FocalMechanism → storage dict (None if no nodal plane)."""
    entry = {"orid": orid}

    # Nodal planes
    if fm.nodal_planes:
        np1 = fm.nodal_planes.nodal_plane_1
        np2 = fm.nodal_planes.nodal_plane_2
        if np1:
            entry["strike1"] = float(np1.strike) if np1.strike is not None else -999.0
            entry["dip1"]    = float(np1.dip) if np1.dip is not None else -999.0
            entry["rake1"]   = float(np1.rake) if np1.rake is not None else -999.0
        if np2:
            entry["strike2"] = float(np2.strike) if np2.strike is not None else -999.0
            entry["dip2"]    = float(np2.dip) if np2.dip is not None else -999.0
            entry["rake2"]   = float(np2.rake) if np2.rake is not None else -999.0

    # Moment tensor
    if fm.moment_tensor and fm.moment_tensor.tensor:
        t = fm.moment_tensor.tensor
        entry["moment_tensor"] = [
            float(t.m_rr or 0), float(t.m_tt or 0), float(t.m_pp or 0),
            float(t.m_rt or 0), float(t.m_rp or 0), float(t.m_tp or 0),
        ]
        if fm.moment_tensor.scalar_moment is not None:
            entry["scalar_moment"] = float(fm.moment_tensor.scalar_moment)

    # P/T/N axes
    if fm.principal_axes:
        for ax_name in ('t_axis', 'p_axis', 'n_axis'):
            ax = getattr(fm.principal_axes, ax_name, None)
            if ax:
                entry[ax_name] = {
                    "azimuth": float(ax.azimuth) if ax.azimuth is not None else -999.0,
                    "plunge":  float(ax.plunge) if ax.plunge is not None else -999.0,
                    "length":  float(ax.length) if ax.length is not None else -999.0,
                }

    # Method / author
    if fm.method_id:
        entry["method"] = str(fm.method_id)
    if fm.creation_info:
        entry["auth"] = fm.creation_info.agency_id or fm.creation_info.author or "?"
    if fm.evaluation_mode:
        entry["evaluation_mode"] = str(fm.evaluation_mode)

    # Check we got at least one nodal plane
    if "strike1" not in entry:
        return None

    return entry


def render_beachball(mechanism: dict, size=400, dpi=100) -> bytes:
    """Render a beachball plot as PNG bytes.

    Shows the beachball with nodal plane labels and P/T axes if available.
    """
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from obspy.imaging.beachball import beach

    s1 = mechanism.get("strike1", 0)
    d1 = mechanism.get("dip1", 0)
    r1 = mechanism.get("rake1", 0)
    mt = mechanism.get("moment_tensor")   # [m_rr, m_tt, m_pp, m_rt, m_rp, m_tp]

    # Determine source type and input for beach()
    if mt and len(mt) == 6 and any(v != 0 for v in mt):
        # Full moment tensor — shows non-double-couple components
        _beach_input = mt
        _source_type = "Moment Tensor"
    else:
        # Double-couple from nodal planes
        _beach_input = [s1, d1, r1]
        _source_type = "Focal Mechanism"

    fig, ax = plt.subplots(1, 1, figsize=(size / dpi, size / dpi), dpi=dpi)
    fig.patch.set_facecolor(theme.get("FOCAL_BG"))
    ax.set_facecolor(theme.get("FOCAL_BG"))

    # Draw beachball
    b = beach(_beach_input, xy=(0, 0), width=180, linewidth=1.5,
              facecolor=theme.get("FOCAL_COMPRESSION"),
              bgcolor=theme.get("FOCAL_DILATATION"),
              edgecolor=theme.get("FOCAL_EDGE"))
    ax.add_collection(b)

    # P and T axis markers
    _axis_r = 70   # radius for axis labels
    for ax_name, label, color in [
        ('p_axis', 'P', theme.get("FOCAL_P_AXIS")),
        ('t_axis', 'T', theme.get("FOCAL_T_AXIS")),
    ]:
        ax_data = mechanism.get(ax_name)
        if ax_data and ax_data.get('azimuth', -999) != -999:
            az = np.radians(ax_data['azimuth'])
            pl = ax_data.get('plunge', 0)
            # Project onto lower hemisphere (stereonet)
            r = _axis_r * np.cos(np.radians(pl))
            x = r * np.sin(az)
            y = r * np.cos(az)
            ax.plot(x, y, 'o', color=color, markersize=10, zorder=10,
                    markeredgecolor='white', markeredgewidth=1)
            ax.text(x, y, f' {label}', color=color, fontsize=12,
                    fontweight='bold', ha='left', va='center', zorder=11)

    ax.set_xlim(-110, 110)
    ax.set_ylim(-110, 110)
    ax.set_aspect('equal')
    ax.axis('off')

    # Title with strike/dip/rake
    s2 = mechanism.get("strike2", -999)
    d2 = mechanism.get("dip2", -999)
    r2 = mechanism.get("rake2", -999)

    title = f"[{_source_type}]  NP1: {s1:.0f}/{d1:.0f}/{r1:.0f}"
    if s2 != -999:
        title += f"    NP2: {s2:.0f}/{d2:.0f}/{r2:.0f}"

    ax.set_title(title, color=theme.get("FG_TEXT"), fontsize=11, pad=10)

    # Scalar moment annotation
    sm = mechanism.get("scalar_moment")
    if sm:
        mw = (2.0 / 3.0) * (np.log10(sm) - 9.1)
        ax.text(0, -100, f"M₀ = {sm:.2e} N·m   Mw = {mw:.1f}",
                color=theme.get("FG_DIM"), fontsize=9, ha='center', va='top')

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=dpi, bbox_inches='tight',
                facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()
