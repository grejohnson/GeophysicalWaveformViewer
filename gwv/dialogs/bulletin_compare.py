# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/bulletin_compare.py — Bulletin Compare window.

Compares the arrivals associated to two origins (e.g. a NEIC bulletin
vs a GFZ-contributed ISC bulletin, or a bulletin vs the analyst's own
solution).  Arrivals are paired by (sta, phase), nearest-in-time within
a tolerance, and presented as a 4-panel plot:

  1. Δt (A − B) vs distance, colored by phase
  2. Δt histogram with median / MAD
  3. Travel-time residual (assoc timeres) vs distance, both origins
  4. Azimuth residual (observed azimuth − esaz) vs distance, both origins

With no Origin B selected, panel 1 falls back to Origin A's residuals
so a single bulletin is still viewable.
"""
import numpy as np

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme

_PAIR_TOL_DEFAULT = 10.0   # s — max |Δt| for a (sta, phase) pair

# Distinct phase colors (cycled)
_PHASE_COLORS = [
    "#4fc3f7", "#ffb74d", "#81c784", "#e57373", "#ba68c8",
    "#fff176", "#4db6ac", "#f06292", "#a1887f", "#90a4ae",
]

_COL_A = "#4fc3f7"   # origin A accent
_COL_B = "#ffb74d"   # origin B accent


def _phase_group(ph):
    """Collapse a phase name to its wave-type group for loose pairing.

    Bulletins name regional branches explicitly (Pn, Pg, PKPdf, …) while
    AutoPick / TauP first-arrival labels are just 'P' or 'S' — exact-name
    pairing would miss almost everything.  The pairing tolerance guards
    against pairing genuinely different branches.
    """
    p = (ph or '').strip()
    if not p:
        return ''
    u = p.upper()
    if u.startswith('LG'):
        return 'S'          # Lg is an S-type crustal phase
    for ch in reversed(p):  # last P/S leg = wave type at the receiver
        if ch in 'PpSs':    # (so depth phase sP groups with P, pS with S)
            return ch.upper()
    return u                # surface waves etc. — keep as-is


def _norm(v, bad=(-1.0, -999.0)):
    """Return float or None for CSS null placeholders."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if any(abs(v - b) < 1e-9 for b in bad) or not np.isfinite(v):
        return None
    return v


def bulletin_compare_dialog():
    """Open the Bulletin Compare window."""
    db = _st._db[0]
    if db is None:
        from ..plot.canvas import set_status
        set_status("Open or create a project before comparing bulletins.")
        return

    origins = db.get_origins()
    if not origins:
        from ..plot.canvas import set_status
        set_status("No origins in the database to compare.")
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Compare Bulletins")
    try:
        from ..plot.export import install_capture
        install_capture(dlg, "bulletin_compare")
    except Exception:
        pass
    dlg.resize(1050, 760)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    mono = QFont("Arial", 12)

    def _lbl(txt):
        l = QLabel(txt); l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    _combo_ss = (
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")

    def _combo():
        c = QComboBox(); c.setFont(mono); c.setStyleSheet(_combo_ss)
        return c

    # ── Row 1: origin selectors ────────────────────────────────────────────
    r1_w = QWidget(); r1_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r1 = QHBoxLayout(r1_w); r1.setContentsMargins(0, 0, 0, 0); r1.setSpacing(6)

    def _o_label(o):
        try:
            t_str = str(UTCDateTime(float(o.get('time', 0))))[:19]
        except Exception:
            t_str = "?"
        return (f"{o.get('orid', '?')}  {str(o.get('auth', '-')).strip():<10s} "
                f"{t_str}  {o.get('lat', 0):.2f},{o.get('lon', 0):.2f}  "
                f"n={o.get('nass', -1)}")

    orig_a_combo = _combo()
    orig_b_combo = _combo()
    orig_b_combo.addItem("— none —")
    for o in origins:
        orig_a_combo.addItem(_o_label(o))
        orig_b_combo.addItem(_o_label(o))
    # Default A = active origin if set
    _cur = _st.state.get("orid")
    for i, o in enumerate(origins):
        if _cur is not None and o.get('orid') == _cur:
            orig_a_combo.setCurrentIndex(i)
            break
    orig_a_combo.setToolTip("Origin A — its associated arrivals form side A.")
    orig_b_combo.setToolTip(
        "Origin B — arrivals paired against Origin A by (sta, phase),\n"
        "nearest in time within the pairing tolerance.\n"
        "'— none —' shows Origin A residuals alone.")

    r1.addWidget(_lbl("Origin A:")); r1.addWidget(orig_a_combo, stretch=1)
    r1.addWidget(_lbl("Origin B:")); r1.addWidget(orig_b_combo, stretch=1)
    outer.addWidget(r1_w)

    # ── Row 2: filters ─────────────────────────────────────────────────────
    r2_w = QWidget(); r2_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r2 = QHBoxLayout(r2_w); r2.setContentsMargins(0, 0, 0, 0); r2.setSpacing(6)

    sta_combo = _combo(); sta_combo.addItem("All stations")
    sta_combo.setToolTip("Restrict all panels to a single station.")
    pha_combo = _combo(); pha_combo.addItem("All phases")
    pha_combo.setToolTip("Restrict all panels to a single phase.")

    tol_sb = QDoubleSpinBox()
    tol_sb.setFont(mono)
    tol_sb.setStyleSheet(
        f"QDoubleSpinBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 4px; }}")
    tol_sb.setRange(0.5, 300.0); tol_sb.setDecimals(1)
    tol_sb.setValue(_PAIR_TOL_DEFAULT); tol_sb.setSuffix(" s")
    tol_sb.setToolTip(
        "Pairing tolerance: a (sta, phase) pair is only formed when the\n"
        "two picks are within this many seconds — prevents P pairing\n"
        "with a depth phase or a different branch.")

    exact_cb = QCheckBox("Exact phase names")
    exact_cb.setFont(mono)
    exact_cb.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    exact_cb.setToolTip(
        "Unchecked (default): pair by wave-type group — 'P' pairs with\n"
        "'Pn'/'Pg'/'PKPdf', 'S' with 'Sn'/'Sg'/'Lg' — so AutoPick or TauP\n"
        "first-arrival labels match bulletin branch names.\n"
        "Checked: pair only when phase names match exactly.")

    r2.addWidget(_lbl("Station:")); r2.addWidget(sta_combo)
    r2.addWidget(_lbl("Phase:")); r2.addWidget(pha_combo)
    r2.addWidget(_lbl("Pair tol:")); r2.addWidget(tol_sb)
    r2.addWidget(exact_cb)
    r2.addStretch()

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:3px 12px;")
    close_btn.clicked.connect(dlg.accept)
    r2.addWidget(close_btn)
    outer.addWidget(r2_w)

    # ── Status ─────────────────────────────────────────────────────────────
    stat_lbl = QLabel("")
    stat_lbl.setFont(mono)
    stat_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    stat_lbl.setWordWrap(True)
    outer.addWidget(stat_lbl)

    # ── Plots ──────────────────────────────────────────────────────────────
    glw = pg.GraphicsLayoutWidget()
    glw.setBackground(theme.get('BG_CANVAS'))
    outer.addWidget(glw, stretch=1)

    def _mk_plot(row, col, title, xlab, ylab):
        p = glw.addPlot(row=row, col=col, title=title)
        p.setMenuEnabled(False)
        p.showGrid(x=True, y=True, alpha=0.2)
        p.setLabel('bottom', xlab)
        p.setLabel('left', ylab)
        for ax in ('bottom', 'left'):
            p.getAxis(ax).setPen(pg.mkPen(theme.get('AXIS_PEN')))
            p.getAxis(ax).setTextPen(pg.mkPen(theme.get('AXIS_TEXT')))
        return p

    p_dt   = _mk_plot(0, 0, "Δt (A − B)", "Distance (°)", "Δt (s)")
    p_hist = _mk_plot(0, 1, "Δt distribution", "Δt (s)", "Count")
    p_res  = _mk_plot(1, 0, "Travel-time residual", "Distance (°)",
                      "timeres (s)")
    p_az   = _mk_plot(1, 1, "Azimuth residual (obs − esaz)", "Distance (°)",
                      "Δ azimuth (°)")

    # ── Data assembly ──────────────────────────────────────────────────────
    _arr_by_arid = {}
    for a in db.get_all_picks():
        try:
            _arr_by_arid[int(a.get('arid'))] = a
        except (TypeError, ValueError):
            pass

    # Station coords for distance fallback (assoc delta may be -1)
    _site = {}
    try:
        for s_row in db.get_all_sites():
            sta = str(s_row.get('sta', '')).strip()
            if sta and s_row.get('lat') is not None:
                _site.setdefault(sta, (float(s_row['lat']),
                                       float(s_row['lon'])))
    except Exception:
        pass

    def _recs_for(orid, o_lat, o_lon):
        """One record per assoc: sta/phase/time/auth/dist/timeres/azres."""
        from obspy.geodetics import locations2degrees
        recs = []
        try:
            assocs = db.get_assocs_for_orid(orid)
        except Exception:
            assocs = []
        for asc in assocs:
            try:
                arid = int(asc.get('arid'))
            except (TypeError, ValueError):
                continue
            arr = _arr_by_arid.get(arid)
            if arr is None:
                continue
            sta = str(asc.get('sta') or arr.get('sta') or '').strip()
            phase = str(asc.get('phase') or arr.get('iphase') or '?').strip()
            dist = _norm(asc.get('delta'))
            if dist is None and sta in _site and o_lat is not None:
                try:
                    dist = float(locations2degrees(
                        o_lat, o_lon, *_site[sta]))
                except Exception:
                    dist = None
            az_obs = _norm(arr.get('azimuth'))
            esaz = _norm(asc.get('esaz'))
            azres = None
            if az_obs is not None and esaz is not None:
                azres = (az_obs - esaz + 180.0) % 360.0 - 180.0
            recs.append({
                'sta': sta, 'phase': phase,
                'time': float(arr.get('time', 0)),
                'auth': str(arr.get('auth', '-')).strip(),
                'dist': dist,
                'timeres': _norm(asc.get('timeres')),
                'azres': azres,
            })
        return recs

    def _pair(recs_a, recs_b, tol, exact):
        """Pair records by (sta, phase) — or (sta, phase-group) when not
        exact — nearest in time within tol."""
        from collections import defaultdict

        def _key(r):
            return (r['sta'],
                    r['phase'] if exact else _phase_group(r['phase']))

        by_key_b = defaultdict(list)
        for r in recs_b:
            by_key_b[_key(r)].append(r)
        pairs, a_only = [], []
        used_b = set()
        for ra in recs_a:
            cands = by_key_b.get(_key(ra), [])
            best = None
            for rb in cands:
                if id(rb) in used_b:
                    continue
                d = abs(ra['time'] - rb['time'])
                if d <= tol and (best is None or
                                 d < abs(ra['time'] - best['time'])):
                    best = rb
            if best is None:
                a_only.append(ra)
            else:
                used_b.add(id(best))
                pairs.append((ra, best))
        b_only = [r for r in recs_b if id(r) not in used_b]
        return pairs, a_only, b_only

    def _refresh(*_):
        idx_a = orig_a_combo.currentIndex()
        if idx_a < 0 or idx_a >= len(origins):
            return
        o_a = origins[idx_a]
        idx_b = orig_b_combo.currentIndex() - 1     # -1 = none
        o_b = origins[idx_b] if 0 <= idx_b < len(origins) else None

        recs_a = _recs_for(o_a.get('orid'), o_a.get('lat'), o_a.get('lon'))
        recs_b = (_recs_for(o_b.get('orid'), o_b.get('lat'), o_b.get('lon'))
                  if o_b is not None else [])

        # Rebuild station / phase filter option lists (preserve selection)
        stas = sorted({r['sta'] for r in recs_a + recs_b} - {''})
        phases = sorted({r['phase'] for r in recs_a + recs_b} - {''})
        for combo, items, all_txt in ((sta_combo, stas, "All stations"),
                                      (pha_combo, phases, "All phases")):
            cur = combo.currentText()
            combo.blockSignals(True)
            combo.clear(); combo.addItem(all_txt); combo.addItems(items)
            i = combo.findText(cur)
            combo.setCurrentIndex(i if i >= 0 else 0)
            combo.blockSignals(False)

        sta_sel = sta_combo.currentText()
        pha_sel = pha_combo.currentText()

        def _keep(r):
            if sta_sel != "All stations" and r['sta'] != sta_sel:
                return False
            if pha_sel != "All phases" and r['phase'] != pha_sel:
                return False
            return True

        recs_a = [r for r in recs_a if _keep(r)]
        recs_b = [r for r in recs_b if _keep(r)]

        auth_a = str(o_a.get('auth', 'A')).strip() or 'A'
        auth_b = (str(o_b.get('auth', 'B')).strip() or 'B') if o_b else None

        for p in (p_dt, p_hist, p_res, p_az):
            p.clear()

        # Phase color map
        all_phases = sorted({r['phase'] for r in recs_a + recs_b})
        pcolor = {ph: _PHASE_COLORS[i % len(_PHASE_COLORS)]
                  for i, ph in enumerate(all_phases)}

        # ── Panels 1 & 2: pairing ─────────────────────────────────────────
        if o_b is not None:
            pairs, a_only, b_only = _pair(recs_a, recs_b, tol_sb.value(),
                                          exact_cb.isChecked())
            p_dt.setTitle(f"Δt  ({auth_a} − {auth_b})")
            p_dt.addLegend(offset=(6, 6),
                           labelTextColor=theme.get('AXIS_TEXT'))
            by_phase = {}
            for ra, rb in pairs:
                by_phase.setdefault(ra['phase'], []).append(
                    (ra['dist'], ra['time'] - rb['time']))
            dts_all = []
            for ph, vals in sorted(by_phase.items()):
                xs = [v[0] for v in vals if v[0] is not None]
                ys = [v[1] for v in vals if v[0] is not None]
                dts_all += [v[1] for v in vals]
                if xs:
                    p_dt.plot(xs, ys, pen=None, symbol='o', symbolSize=7,
                              symbolBrush=pcolor[ph], symbolPen=None,
                              name=ph)
            p_dt.addLine(y=0, pen=pg.mkPen(theme.get('FG_DIM'),
                                           style=Qt.PenStyle.DashLine))

            # Histogram
            if dts_all:
                dts = np.asarray(dts_all, float)
                med = float(np.median(dts))
                mad = float(np.median(np.abs(dts - med)))
                nbins = max(10, min(40, len(dts) // 3))
                cnt, edges = np.histogram(dts, bins=nbins)
                p_hist.plot(edges, cnt, stepMode="center", fillLevel=0,
                            brush=pg.mkBrush(_COL_A + "90"),
                            pen=pg.mkPen(_COL_A))
                p_hist.addLine(x=med, pen=pg.mkPen(
                    theme.get('FG_TEXT'), style=Qt.PenStyle.DashLine))
                p_hist.setTitle(
                    f"Δt distribution  median={med:+.2f} s  MAD={mad:.2f} s")
            else:
                p_hist.setTitle("Δt distribution — no pairs")

            stat_lbl.setText(
                f"{len(pairs)} pair(s) within ±{tol_sb.value():.1f} s   |   "
                f"{auth_a}-only: {len(a_only)}   {auth_b}-only: {len(b_only)}")
        else:
            # Single-origin mode: Δt panel shows A residuals instead
            p_dt.setTitle(f"{auth_a} residuals (single origin)")
            p_dt.addLegend(offset=(6, 6),
                           labelTextColor=theme.get('AXIS_TEXT'))
            by_phase = {}
            for r in recs_a:
                if r['timeres'] is not None and r['dist'] is not None:
                    by_phase.setdefault(r['phase'], []).append(
                        (r['dist'], r['timeres']))
            res_all = []
            for ph, vals in sorted(by_phase.items()):
                xs, ys = zip(*vals)
                res_all += list(ys)
                p_dt.plot(xs, ys, pen=None, symbol='o', symbolSize=7,
                          symbolBrush=pcolor[ph], symbolPen=None, name=ph)
            p_dt.addLine(y=0, pen=pg.mkPen(theme.get('FG_DIM'),
                                           style=Qt.PenStyle.DashLine))
            if res_all:
                res = np.asarray(res_all, float)
                med = float(np.median(res))
                mad = float(np.median(np.abs(res - med)))
                nbins = max(10, min(40, len(res) // 3))
                cnt, edges = np.histogram(res, bins=nbins)
                p_hist.plot(edges, cnt, stepMode="center", fillLevel=0,
                            brush=pg.mkBrush(_COL_A + "90"),
                            pen=pg.mkPen(_COL_A))
                p_hist.addLine(x=med, pen=pg.mkPen(
                    theme.get('FG_TEXT'), style=Qt.PenStyle.DashLine))
                p_hist.setTitle(
                    f"Residual distribution  median={med:+.2f} s  "
                    f"MAD={mad:.2f} s")
            else:
                p_hist.setTitle("Residual distribution — no residuals")
            stat_lbl.setText(
                f"{len(recs_a)} arrival(s) for {auth_a} — select Origin B "
                f"to compare.")

        # ── Panel 3: timeres vs distance, both origins ────────────────────
        p_res.addLegend(offset=(6, 6),
                        labelTextColor=theme.get('AXIS_TEXT'))
        for recs, col, name in ((recs_a, _COL_A, auth_a),
                                (recs_b, _COL_B, auth_b)):
            if not recs or name is None:
                continue
            xs = [r['dist'] for r in recs
                  if r['dist'] is not None and r['timeres'] is not None]
            ys = [r['timeres'] for r in recs
                  if r['dist'] is not None and r['timeres'] is not None]
            if xs:
                p_res.plot(xs, ys, pen=None, symbol='o', symbolSize=7,
                           symbolBrush=col, symbolPen=None, name=name)
        p_res.addLine(y=0, pen=pg.mkPen(theme.get('FG_DIM'),
                                        style=Qt.PenStyle.DashLine))

        # ── Panel 4: azimuth residual vs distance ─────────────────────────
        p_az.addLegend(offset=(6, 6),
                       labelTextColor=theme.get('AXIS_TEXT'))
        _any_az = False
        for recs, col, name in ((recs_a, _COL_A, auth_a),
                                (recs_b, _COL_B, auth_b)):
            if not recs or name is None:
                continue
            xs = [r['dist'] for r in recs
                  if r['dist'] is not None and r['azres'] is not None]
            ys = [r['azres'] for r in recs
                  if r['dist'] is not None and r['azres'] is not None]
            if xs:
                _any_az = True
                p_az.plot(xs, ys, pen=None, symbol='o', symbolSize=7,
                          symbolBrush=col, symbolPen=None, name=name)
        p_az.addLine(y=0, pen=pg.mkPen(theme.get('FG_DIM'),
                                       style=Qt.PenStyle.DashLine))
        if not _any_az:
            p_az.setTitle("Azimuth residual — no azimuth data")
        else:
            p_az.setTitle("Azimuth residual (obs − esaz)")

    orig_a_combo.currentIndexChanged.connect(_refresh)
    orig_b_combo.currentIndexChanged.connect(_refresh)
    sta_combo.currentTextChanged.connect(_refresh)
    pha_combo.currentTextChanged.connect(_refresh)
    tol_sb.valueChanged.connect(_refresh)
    exact_cb.toggled.connect(_refresh)

    _refresh()
    dlg.show()
