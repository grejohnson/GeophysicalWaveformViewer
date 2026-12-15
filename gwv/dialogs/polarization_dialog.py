# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/polarization_dialog.py — 3-Component polarization analysis.

Layout:
  Left:   Attribute panels (envelope, radial, rectilinearity, planarity,
          incidence) vs time with the gold ref-window band
  Right:  Three 2D hodograms (N-E, Z-N, Z-E) of the headline window

Computes eigenvalue decomposition for rectilinearity, planarity,
back-azimuth, and incidence angle.  "Accept BAZ" writes the
polarization-derived back-azimuth to the arrival table.

Launched from Analyze menu.
"""

import numpy as np
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QWidget, QDoubleSpinBox, QFrame, QCheckBox, QLineEdit,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..constants import DEBUG_LEVEL as _DL


# ── Eigenvalue polarization analysis ─────────────────────────────────────────

def _polarization_analysis(z, n, e):
    """
    Compute polarization attributes from 3-component data.

    Returns dict with:
      baz         — back-azimuth (degrees, 0-360)
      incidence   — incidence angle (degrees from vertical, 0=down)
      rectilin    — rectilinearity (0=circular, 1=linear)
      planarity   — planarity (0=3D, 1=planar)
      eigvals     — eigenvalues [lam1, lam2, lam3] descending
      eigvecs     — eigenvectors as columns, principal axis = col 0
    """
    data = np.column_stack([e, n, z]).astype(np.float64)
    data -= data.mean(axis=0)
    cov = np.cov(data.T)

    eigvals, eigvecs = np.linalg.eigh(cov)
    idx = np.argsort(eigvals)[::-1]
    eigvals = eigvals[idx]
    eigvecs = eigvecs[:, idx]

    lam1, lam2, lam3 = eigvals
    total = lam1 + lam2 + lam3
    if total <= 0:
        return {'baz': 0, 'incidence': 0, 'rectilin': 0, 'planarity': 0,
                'eigvals': eigvals, 'eigvecs': eigvecs}

    rectilin = 1.0 - (lam2 + lam3) / (2.0 * lam1) if lam1 > 0 else 0.0
    planarity = 1.0 - (2.0 * lam3) / (lam1 + lam2) if (lam1 + lam2) > 0 else 0.0

    v = eigvecs[:, 0]   # [e_comp, n_comp, z_comp]
    if v[2] < 0:
        v = -v

    baz = np.degrees(np.arctan2(v[0], v[1])) % 360.0
    horiz = np.sqrt(v[0]**2 + v[1]**2)
    incidence = np.degrees(np.arctan2(horiz, v[2]))

    return {
        'baz': float(baz),
        'incidence': float(incidence),
        'rectilin': float(np.clip(rectilin, 0, 1)),
        'planarity': float(np.clip(planarity, 0, 1)),
        'eigvals': eigvals,
        'eigvecs': eigvecs,
    }


# ── Find 3-component groups ──────────────────────────────────────────────────

def _get_hang_vang(tr, epoch, default_hang=0.0, default_vang=90.0):
    """hang/vang of *tr*'s sensor at *epoch* — same order First-motion
    uses: StationXML orientation (exact location), then the CSS sitechan
    row under the loc-packed chan (co-located sensors, e.g. BHN00), then
    the plain chan; else the defaults.  The CSS row the trace's waveform
    is linked to (wfdisc.chanid) is tried before the name lookups."""
    sta  = tr.stats.station
    chan = tr.stats.channel
    loc  = tr.stats.location or ''
    inv = _st._inventory[0]
    if inv is not None:
        locs = [loc] if loc else ['', '*']
        for _l in locs:
            try:
                sel = inv.select(network=tr.stats.network or '*',
                                 station=sta, location=_l, channel=chan,
                                 time=UTCDateTime(epoch))
                for _n in sel:
                    for _s in _n:
                        for ch in _s:
                            if ch.azimuth is not None and ch.dip is not None:
                                # SEED dip −90 = up; CSS vang 0 = up
                                return float(ch.azimuth), float(ch.dip) + 90.0
            except Exception:
                pass
    db = _st._db[0]
    if db is not None:
        from ..datasources.wfdisc_source import pack_chan_loc
        # the sitechan row this trace's waveform is linked to (chanid),
        # then by name: loc-packed chan before plain
        def _rows():
            try:
                yield db.get_sitechan_for_trace(
                    sta, chan, loc, epoch, wfid=getattr(tr, '_wfid', None))
            except Exception:
                pass
            for c in dict.fromkeys((pack_chan_loc(chan, loc), chan)):
                try:
                    yield db.get_sitechan(sta, c, epoch)
                except Exception:
                    pass
        for row in _rows():
            if row:
                h = row.get('hang')
                v = row.get('vang')
                if (h is not None and v is not None
                        and h != -1.0 and v != -1.0):
                    return float(h), float(v)
    return default_hang, default_vang


def _find_3c_groups():
    """Find stations with 3-component seismic data loaded."""
    unique = _st.state.get("unique_traces", [])
    if not unique:
        return []

    from collections import defaultdict
    groups = defaultdict(dict)
    for tr in unique:
        sta = tr.stats.station
        chan = tr.stats.channel
        if len(chan) < 3:
            continue
        band_inst = chan[:2]
        orient = chan[2]
        loc = tr.stats.location or ''
        key = (sta, tr.stats.network, band_inst, loc)
        groups[key][orient] = tr

    result = []
    for (sta, net, band_inst, loc), chans in groups.items():
        z_tr = chans.get('Z')
        if z_tr is None:
            continue
        if 'N' in chans and 'E' in chans:
            h1_tr, h2_tr = chans['N'], chans['E']
            codes = ('Z', 'N', 'E')
        elif '1' in chans and '2' in chans:
            h1_tr, h2_tr = chans['1'], chans['2']
            codes = ('Z', '1', '2')
        else:
            continue
        result.append((sta, net, band_inst, loc, [z_tr, h1_tr, h2_tr], codes))

    return result


def _rotate_to_ne(d_h1, d_h2, hang1, hang2):
    """Rotate two horizontal components to true North and East."""
    a1 = np.radians(hang1)
    a2 = np.radians(hang2)
    det = np.cos(a1) * np.sin(a2) - np.sin(a1) * np.cos(a2)
    if abs(det) < 1e-10:
        return d_h1, d_h2
    d_n = ( np.sin(a2) * d_h1 - np.sin(a1) * d_h2) / det
    d_e = (-np.cos(a2) * d_h1 + np.cos(a1) * d_h2) / det
    return d_n, d_e


# ── Human-UTC time helpers ────────────────────────────────────────────────────

def _fmt_utc(epoch):
    """Epoch seconds → 'YYYY-MM-DD HH:MM:SS.ss' UTC string."""
    return str(UTCDateTime(float(epoch)))[:22].replace("T", " ")


def _parse_utc(text):
    """Human UTC string → epoch seconds, or None on parse failure."""
    try:
        return float(UTCDateTime(str(text).strip()))
    except Exception:
        return None


# ── Main dialog ───────────────────────────────────────────────────────────────

def polarization_dialog():
    """Open the 3-component polarization analysis dialog."""
    pw = _st.state.get("canvas")
    parent = _st.main_window[0]

    groups_3c = _find_3c_groups()
    if not groups_3c:
        from ..plot.canvas import set_status
        set_status("Polarization requires 3-component seismic data (Z/N/E or Z/1/2).")
        return

    # Get time window from dual cursor or view
    if _st._dual_region[0] is not None:
        vt0, vt1 = _st._dual_region[0].getRegion()
    elif pw is not None:
        vt0, vt1 = pw.viewRange()[0]
    else:
        tr0 = groups_3c[0][3][0]
        vt0, vt1 = float(tr0.stats.starttime), float(tr0.stats.endtime)

    # ── Build dialog ──────────────────────────────────────────────────────────
    dlg = QDialog(parent)
    dlg.setWindowTitle("Polarization Analysis — 3-Component")
    from ..plot.export import install_capture
    install_capture(dlg, "polarization")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    dlg.resize(1200, 700)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_WINDOW')}; color:{theme.get('FG_TEXT')};")

    if not hasattr(_st, '_polar_windows'):
        _st._polar_windows = []
    _st._polar_windows.append(dlg)

    def _cleanup(code=None):
        if dlg in _st._polar_windows:
            _st._polar_windows.remove(dlg)
    dlg.finished.connect(_cleanup)

    mono = QFont("Arial", 11)
    bold = QFont("Arial", 11, QFont.Weight.Bold)
    small = QFont("Arial", 10)

    def _lbl(text, font=mono, color=None):
        color = color or theme.get('FG_DIM')
        w = QLabel(text); w.setFont(font)
        w.setStyleSheet(f"color:{color}; background:transparent;")
        return w

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(6)

    # ── Station selector + controls ───────────────────────────────────────────
    top_row = QWidget()
    top_row.setStyleSheet("background:transparent;")
    top_lay = QHBoxLayout(top_row)
    top_lay.setContentsMargins(0, 0, 0, 0)
    top_lay.setSpacing(8)

    top_lay.addWidget(_lbl("Station:", font=bold))
    sta_combo = QComboBox()
    sta_combo.setFont(mono)
    sta_combo.setStyleSheet(
        f"QComboBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px 6px;}}"
        f"QComboBox QAbstractItemView{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};}}")
    for sta, net, band_inst, loc, traces, codes in groups_3c:
        loc_str = f".{loc}" if loc and loc.strip() else ""
        label = f"{net}.{sta}{loc_str} ({band_inst}{codes[0]}/{band_inst}{codes[1]}/{band_inst}{codes[2]})"
        sta_combo.addItem(label, userData=(sta, net, band_inst, loc, traces, codes))
    sta_combo.setToolTip(
        "Loaded stations with a full 3-component set\n"
        "(Z plus N/E or 1/2 horizontals, same band/instrument code).")
    top_lay.addWidget(sta_combo)

    top_lay.addWidget(_lbl("Window:"))
    _edit_ok  = (f"QLineEdit{{background:{theme.get('BG_INPUT')};"
                 f"color:{theme.fg_for('BG_INPUT')};"
                 "border:1px solid transparent;padding:2px 4px;}")
    _edit_bad = (f"QLineEdit{{background:{theme.get('BG_INPUT')};"
                 f"color:{theme.get('FG_ERROR')};"
                 f"border:1px solid {theme.get('DANGER')};padding:2px 4px;}}")
    t0_edit = QLineEdit(_fmt_utc(vt0))
    t1_edit = QLineEdit(_fmt_utc(vt1))
    for ed in (t0_edit, t1_edit):
        ed.setFont(small); ed.setFixedWidth(180)
        ed.setStyleSheet(_edit_ok)
        ed.setToolTip("UTC time, e.g. 2026-06-08 17:45:00.0")
    top_lay.addWidget(t0_edit)
    top_lay.addWidget(_lbl("to"))
    top_lay.addWidget(t1_edit)

    filter_cb = QCheckBox("Apply filter")
    filter_cb.setChecked(True)
    filter_cb.setToolTip(
        "Filter all three components with the selected station's effective\n"
        "band — its per-lane filter override if one is set, otherwise the\n"
        "global canvas band (zero-phase Butterworth) — before the\n"
        "eigen-analysis.  The band in use is shown at top right.\n"
        "Unchecked = raw data.")
    filter_cb.setStyleSheet(
        f"QCheckBox{{color:{theme.get('FG_DIM')}; background:transparent;}}")
    filter_cb.setFont(small)
    top_lay.addWidget(filter_cb)

    orient_cb = QCheckBox("Orientation correction")
    orient_cb.setChecked(True)
    orient_cb.setToolTip("Rotate 1/2 channels to N/E using hang/vang metadata.\n"
                         "If no metadata, assumes 1=N (hang=0) and 2=E (hang=90).")
    orient_cb.setStyleSheet(
        f"QCheckBox{{color:{theme.get('FG_DIM')}; background:transparent;}}")
    orient_cb.setFont(small)
    top_lay.addWidget(orient_cb)

    compute_btn = QPushButton("Compute")
    compute_btn.setFont(bold)
    compute_btn.setToolTip(
        "Eigen-decompose the 3-component covariance matrix:\n"
        "back-azimuth, incidence, rectilinearity, planarity,\n"
        "plus sliding-window attribute traces and hodograms.\n"
        "Nothing is saved until you click Accept BAZ.")
    compute_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')};"
        f"color:{theme.fg_for('ACCENT')};border:none;padding:5px 14px;")
    top_lay.addWidget(compute_btn)
    top_lay.addStretch()

    # Filter readout — top-right, 2 rows: exactly what the eigen-analysis
    # will filter with, so "Apply filter" is never a black box.
    filt_lbl = QLabel("")
    filt_lbl.setFont(small)
    filt_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    filt_lbl.setStyleSheet(f"color:{theme.get('FG_DIM')}; background:transparent;")
    top_lay.addWidget(filt_lbl)
    outer.addWidget(top_row)

    def _eff_band():
        """Effective filter for the selected 3C group — the Z trace's
        per-slot override when present, else the global canvas band
        (same precedence as dsp._mk_cache_key).  Returns (fmin, fmax, src)."""
        from ..dsp import slot_id as _sid
        _cd = sta_combo.currentData()
        if not _cd or len(_cd) < 6:
            return 0.0, 0.0, "canvas"
        _trs = _cd[4]
        f = _st._slot_filter.get(_sid(_trs[0]))
        if f:
            # Warn if the horizontals carry a *different* override — the
            # Z-lane band is applied to all three components regardless.
            for _t in _trs[1:3]:
                _fh = _st._slot_filter.get(_sid(_t))
                if _fh and tuple(_fh) != tuple(f):
                    print(f"  [POLAR] WARNING {_t.id}: lane filter {_fh} "
                          f"differs from Z lane {f} — using Z lane band")
            return float(f[0]), float(f[1]), "lane"
        return (float(_st.state.get("freqmin", 0.0)),
                float(_st.state.get("freqmax", 0.0)), "canvas")

    def _update_filt_lbl():
        from ..dsp import filter_label
        if not filter_cb.isChecked():
            filt_lbl.setText("filter off\nraw data")
            return
        fmin, fmax, src = _eff_band()
        lbl = filter_label(fmin, fmax)
        if lbl == "no filter":
            filt_lbl.setText("no filter set\nraw data")
        else:
            filt_lbl.setText(f"{lbl} · {src}\n4-pole Butterworth · zero-phase")

    filter_cb.toggled.connect(lambda *_: _update_filt_lbl())
    sta_combo.currentIndexChanged.connect(lambda *_: _update_filt_lbl())
    from ..signals import _sigs_ref, connect_until_closed
    _s = _sigs_ref()
    if _s:
        connect_until_closed(dlg, _s.filter_changed, _update_filt_lbl)
    _update_filt_lbl()

    # ── Reference-time row (headline analysis window) ─────────────────────────
    ref_row = QWidget()
    ref_row.setStyleSheet("background:transparent;")
    ref_lay = QHBoxLayout(ref_row)
    ref_lay.setContentsMargins(0, 0, 0, 0)
    ref_lay.setSpacing(8)

    ref_lay.addWidget(_lbl("Ref time:", font=bold))
    ref_combo = QComboBox()
    ref_combo.setEditable(True)
    ref_combo.setFont(small)
    ref_combo.setMinimumWidth(260)
    ref_combo.setStyleSheet(
        f"QComboBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px 6px;}}"
        f"QComboBox QAbstractItemView{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};}}")
    ref_combo.lineEdit().setStyleSheet(_edit_ok)
    ref_combo.setToolTip(
        "Phase onset for the headline BAZ/incidence analysis window.\n"
        "Pick from this station's picks / TauP predictions, or type any UTC time.\n"
        "Blank = full-window analysis (Accept BAZ disabled).")
    ref_lay.addWidget(ref_combo)

    ref_lay.addWidget(_lbl("window:"))
    before_spin = QDoubleSpinBox()
    after_spin = QDoubleSpinBox()
    for sp, pre, val in ((before_spin, "\u2212", 2.0), (after_spin, "+", 13.0)):
        sp.setRange(0.0, 3600.0); sp.setDecimals(1); sp.setSingleStep(0.5)
        sp.setValue(val); sp.setPrefix(pre); sp.setSuffix(" s")
        sp.setStyleSheet(
            f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px;}}")
        sp.setFont(small); sp.setFixedWidth(90)
        ref_lay.addWidget(sp)
    before_spin.setToolTip("Seconds before ref time")
    after_spin.setToolTip("Seconds after ref time")
    ref_lay.addStretch()
    outer.addWidget(ref_row)

    def _populate_ref():
        """Refill the ref combo for the current station: blank, picks, predictions.
        Never auto-selects — opens blank (full-window mode)."""
        cd = sta_combo.currentData()
        ref_combo.blockSignals(True)
        ref_combo.clear()
        ref_combo.addItem("", userData=None)   # blank = full-window mode
        if cd is not None and len(cd) >= 6:
            sta, loc = cd[0], (cd[3] or '')
            from ..datasources.wfdisc_source import split_chan_loc
            pick_entries = []
            for p in _st._db_picks:
                if p.get('sta') == sta and p.get('time') is not None:
                    # co-located sensors: skip picks packed for another
                    # location (plain-chan picks are kept)
                    _ploc = split_chan_loc(str(p.get('chan') or ''))[1]
                    if _ploc and _ploc != loc:
                        continue
                    pick_entries.append(
                        (float(p['time']),
                         f"{p.get('phase') or '?'}  {_fmt_utc(p['time'])}"))
            pick_entries.sort()
            pred_entries = []
            from .. import predictions as _pred
            res = _pred._results.get(sta)
            if res:
                for phase, t in res.get("ticks", []):
                    pred_entries.append(
                        (float(t), f"{phase} (pred)  {_fmt_utc(t)}"))
            pred_entries.sort()
            for t, label in pick_entries + pred_entries:
                ref_combo.addItem(label, userData=t)
        ref_combo.setCurrentIndex(0)
        ref_combo.blockSignals(False)

    def _on_ref_selected(idx):
        """Replace the pick/prediction label with the bare UTC time so it parses."""
        t = ref_combo.itemData(idx)
        ref_combo.setCurrentText("" if t is None else _fmt_utc(t))

    ref_combo.activated.connect(_on_ref_selected)
    sta_combo.currentIndexChanged.connect(lambda *_: _populate_ref())
    _populate_ref()

    # ── Panel visibility toggles ────────────────────────────────────────────
    toggle_row = QWidget()
    toggle_row.setStyleSheet("background:transparent;")
    toggle_lay = QHBoxLayout(toggle_row)
    toggle_lay.setContentsMargins(0, 0, 0, 0)
    toggle_lay.setSpacing(4)
    toggle_lay.addWidget(_lbl("Show:", font=small))

    _panel_names = ["Envelope", "Radial", "Rectilin.", "Planarity", "Incidence"]
    _panel_toggles = []
    _toggle_on  = (f"background:{theme.get('ACCENT')};"
                   f"color:{theme.fg_for('ACCENT')};"
                   "border:none;padding:3px 8px;border-radius:3px;")
    _toggle_off = (f"background:{theme.get('BG_INPUT')};"
                   f"color:{theme.get('FG_DIM')};"
                   "border:none;padding:3px 8px;border-radius:3px;")

    for name in _panel_names:
        tb = QPushButton(name)
        tb.setFont(small)
        tb.setCheckable(True)
        tb.setChecked(True)
        tb.setStyleSheet(_toggle_on)
        toggle_lay.addWidget(tb)
        _panel_toggles.append(tb)

    toggle_lay.addStretch()
    outer.addWidget(toggle_row)

    # ── Main content: traces (left) + hodograms (right) ───────────────────────
    content = QWidget()
    content.setStyleSheet("background:transparent;")
    content_lay = QHBoxLayout(content)
    content_lay.setContentsMargins(0, 0, 0, 0)
    content_lay.setSpacing(6)

    # Left panel: 5 stacked panels
    attr_widget = QWidget()
    attr_widget.setStyleSheet("background:transparent;")
    attr_lay = QVBoxLayout(attr_widget)
    attr_lay.setContentsMargins(0, 0, 0, 0)
    attr_lay.setSpacing(2)

    def _date_axis():
        # Human-readable UTC time ticks (same as the main canvas), not
        # raw epoch floats.
        da = pg.DateAxisItem(orientation='bottom')
        da.utcOffset = 0
        return da

    plot_env  = pg.PlotWidget(title="Total Amplitude  √(Z²+N²+E²)",
                              axisItems={'bottom': _date_axis()})
    plot_rad  = pg.PlotWidget(title="Radial Projection (principal axis)",
                              axisItems={'bottom': _date_axis()})
    plot_rect = pg.PlotWidget(title="Rectilinearity",
                              axisItems={'bottom': _date_axis()})
    plot_plan = pg.PlotWidget(title="Planarity",
                              axisItems={'bottom': _date_axis()})
    plot_inc  = pg.PlotWidget(title="Incidence Angle (°)",
                              axisItems={'bottom': _date_axis()})
    _attr_plots = [plot_env, plot_rad, plot_rect, plot_plan, plot_inc]
    for ap in _attr_plots:
        # The app-wide useOpenGL=True viewport does not render
        # LinearRegionItem brush fills (same GL hole as the PSD band
        # fills) — the gold ref-window band showed only its edge lines
        # on screen while hi-res exports (QPainter path) shaded it.
        # These panels are lightweight; raster them like the PSD plots.
        ap.useOpenGL(False)
        ap.setBackground(theme.get('BG_CANVAS'))
        ap.showGrid(x=True, y=True, alpha=0.2)
        ap.getAxis('bottom').setStyle(tickFont=QFont("Arial", 8))
        ap.getAxis('left').setStyle(tickFont=QFont("Arial", 8))
        attr_lay.addWidget(ap)

    plot_rect.setYRange(0, 1, padding=0.05)
    plot_plan.setYRange(0, 1, padding=0.05)
    plot_inc.setYRange(0, 90, padding=0.05)

    # Link all x-axes
    plot_env.setXLink(plot_rect)
    plot_rad.setXLink(plot_rect)
    plot_plan.setXLink(plot_rect)
    plot_inc.setXLink(plot_rect)

    # Wire toggle buttons to show/hide panels with equal sizing
    def _equalize_panels():
        """Force all visible panels to equal height."""
        visible = [ap for ap in _attr_plots if ap.isVisible()]
        if not visible:
            return
        for ap in _attr_plots:
            if ap.isVisible():
                ap.setMinimumHeight(0)
                ap.setMaximumHeight(16777215)
        # Set equal stretch by matching sizes
        for ap in _attr_plots:
            sp = ap.sizePolicy()
            sp.setVerticalStretch(1 if ap.isVisible() else 0)
            ap.setSizePolicy(sp)
        attr_widget.updateGeometry()

    def _make_toggle(idx):
        def _toggled(checked):
            _attr_plots[idx].setVisible(checked)
            _panel_toggles[idx].setStyleSheet(_toggle_on if checked else _toggle_off)
            _equalize_panels()
        return _toggled

    for i, tb in enumerate(_panel_toggles):
        tb.toggled.connect(_make_toggle(i))

    # Set initial equal stretch on all panels
    for ap in _attr_plots:
        sp = ap.sizePolicy()
        sp.setVerticalStretch(1)
        ap.setSizePolicy(sp)

    content_lay.addWidget(attr_widget, stretch=2)

    # Right panel: 3 hodograms stacked
    hodo_widget = QWidget()
    hodo_widget.setStyleSheet("background:transparent;")
    hodo_lay = QVBoxLayout(hodo_widget)
    hodo_lay.setContentsMargins(0, 0, 0, 0)
    hodo_lay.setSpacing(2)

    hodo_ne = pg.PlotWidget(title="N vs E")
    hodo_zn = pg.PlotWidget(title="Z vs N")
    hodo_ze = pg.PlotWidget(title="Z vs E")
    _hodo_plots = [hodo_ne, hodo_zn, hodo_ze]
    for hp in _hodo_plots:
        hp.setBackground(theme.get('BG_CANVAS'))
        hp.setFixedWidth(280)
        hp.showGrid(x=True, y=True, alpha=0.3)
        hp.setAspectLocked(True)
        hp.getAxis('bottom').setStyle(tickFont=QFont("Arial", 8))
        hp.getAxis('left').setStyle(tickFont=QFont("Arial", 8))
        hodo_lay.addWidget(hp)

    hodo_ne.setLabel('bottom', 'East')
    hodo_ne.setLabel('left', 'North')
    hodo_zn.setLabel('bottom', 'North')
    hodo_zn.setLabel('left', 'Z')
    hodo_ze.setLabel('bottom', 'East')
    hodo_ze.setLabel('left', 'Z')

    content_lay.addWidget(hodo_widget)
    outer.addWidget(content, stretch=1)

    # ── Lock / stamps row (above the separator) ───────────────────────────────
    ctrl_row = QWidget()
    ctrl_row.setStyleSheet("background:transparent;")
    ctrl_lay = QHBoxLayout(ctrl_row)
    ctrl_lay.setContentsMargins(0, 0, 0, 0)
    ctrl_lay.setSpacing(8)

    # Lock: freeze the current curves for A/B sensor comparison (e.g.
    # loc 00 surface STS vs loc 10 borehole KS54000 on the same pier).
    lock_btn = QPushButton("Lock")
    lock_btn.setFont(small)
    lock_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:5px 10px;")
    lock_btn.setToolTip(
        "Freeze the current attribute curves and hodogram in their full\n"
        "colors — the next Compute (e.g. another loc code of the same\n"
        "station) draws in a lighter shade on top for direct comparison.")
    ctrl_lay.addWidget(lock_btn)

    clear_lock_btn = QPushButton("Clear Lock")
    clear_lock_btn.setFont(small)
    clear_lock_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:5px 10px;")
    clear_lock_btn.setToolTip("Remove the frozen comparison curves.")
    ctrl_lay.addWidget(clear_lock_btn)

    ctrl_lay.addStretch()

    # Result stamps (right-justified): what went into the live result and —
    # when a lock is present — the frozen comparison.
    stamp_live_lbl = QLabel("")
    stamp_lock_lbl = QLabel("")
    for _sl in (stamp_live_lbl, stamp_lock_lbl):
        _sl.setFont(small)
        _sl.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:transparent;")
        _sl.setAlignment(Qt.AlignmentFlag.AlignRight |
                         Qt.AlignmentFlag.AlignVCenter)
    stamp_col = QVBoxLayout()
    stamp_col.setContentsMargins(0, 0, 0, 0)
    stamp_col.setSpacing(0)
    stamp_col.addWidget(stamp_live_lbl)
    stamp_col.addWidget(stamp_lock_lbl)
    ctrl_lay.addLayout(stamp_col)

    def _fmt_stamp(cs):
        s = f"{cs['desc']}  {cs['win_stamp']}"
        if cs.get('res_stamp'):
            s += f"  {cs['res_stamp']}"
        return s

    def _update_stamps():
        lc = _data.get('last_curves')
        lk = _data.get('lock')
        # When a lock is shown alongside a live result, say which is which:
        # locked curves keep full color, live curves render lighter — the
        # stamp text and its own brightness mirror that convention.
        both = lc is not None and lk is not None and lk is not lc
        live_tag = "Result (lighter curves)" if both else "Result"
        stamp_live_lbl.setText(
            f"{live_tag}: {_fmt_stamp(lc)}" if lc else "")
        stamp_lock_lbl.setText(
            f"Locked Result (full-color curves): {_fmt_stamp(lk)}"
            if lk else "")
        stamp_live_lbl.setStyleSheet(
            f"color:{theme.get('FG_DIM') if both else theme.get('FG_TEXT')};"
            "background:transparent;")
        stamp_lock_lbl.setStyleSheet(
            f"color:{theme.get('FG_TEXT')}; background:transparent;")

    outer.addWidget(ctrl_row)

    # ── Results + BAZ + Accept (single row) ───────────────────────────────────
    sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color:{theme.get('BORDER')};"); outer.addWidget(sep)

    _btn_style_off = (f"background:{theme.get('BG_INPUT')};"
                      f"color:{theme.fg_for('BG_INPUT')};"
                      f"border:1px solid {theme.get('BORDER')};padding:5px 14px;")
    _btn_style_on  = (f"background:{theme.get('ACCENT')};"
                      f"color:{theme.fg_for('ACCENT')};"
                      f"border:1px solid {theme.get('ACCENT_LIGHT')};padding:5px 14px;")

    result_row = QWidget()
    result_row.setStyleSheet("background:transparent;")
    baz_lay = QHBoxLayout(result_row)
    baz_lay.setContentsMargins(0, 0, 0, 0)
    baz_lay.setSpacing(8)

    res_lbl = QLabel("Click Compute to analyze.")
    res_lbl.setFont(QFont("Arial", 12))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:transparent;")
    baz_lay.addWidget(res_lbl, stretch=1)

    baz_lay.addWidget(_lbl("180° ambiguity — select correct BAZ:", font=bold,
                           color=theme.get('FG_SESSION')))

    baz_a_btn = QPushButton("---°")
    baz_a_btn.setFont(bold)
    baz_a_btn.setStyleSheet(_btn_style_off)
    baz_a_btn.setEnabled(False)
    baz_lay.addWidget(baz_a_btn)
    _baz_tip = (
        "The eigenvector gives a line, not a direction — the true\n"
        "back-azimuth is one of these two. The first-motion arrow marks\n"
        "the candidate consistent with the P onset; pick one to enable\n"
        "Accept BAZ.")
    baz_a_btn.setToolTip(_baz_tip)

    baz_b_btn = QPushButton("---°")
    baz_b_btn.setFont(bold)
    baz_b_btn.setStyleSheet(_btn_style_off)
    baz_b_btn.setEnabled(False)
    baz_b_btn.setToolTip(_baz_tip)
    baz_lay.addWidget(baz_b_btn)

    accept_btn = QPushButton("Accept BAZ")
    accept_btn.setFont(bold)
    accept_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')};"
        f"color:{theme.fg_for('SUCCESS')};border:none;padding:5px 14px;")
    accept_btn.setEnabled(False)
    accept_btn.setToolTip(
        "Write the selected back-azimuth to the arrival table as a\n"
        "P pick at the Ref time (auth GWV_POLAR). Requires a Ref time\n"
        "and a selected BAZ candidate.")
    baz_lay.addWidget(accept_btn)

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:5px 14px;")
    close_btn.clicked.connect(dlg.close)
    baz_lay.addWidget(close_btn)

    outer.addWidget(result_row)

    # ── Internal state ────────────────────────────────────────────────────────
    _data = {
        't_arr': None,       # time array (epoch)
        'd_z': None,         # Z component (normalized)
        'd_n': None,         # N component (normalized)
        'd_e': None,         # E component (normalized)
        'sr': 0.0,
        'pol': None,
        'selected_baz': None,
        'ref_time': None,    # epoch of ref onset (None = full-window mode)
        'hodo': None,        # (e, n, z) arrays behind the static hodograms
        'last_curves': None, # snapshot of the last computed curves (for Lock)
        'lock': None,        # frozen curve snapshot (None = unlocked)
    }

    _all_panels = _attr_plots

    # Ref-window shaded band (gold) on all 5 panels
    _ref_regions = []
    for panel in _all_panels:
        rreg = pg.LinearRegionItem(
            values=(0, 1), movable=False,
            brush=pg.mkBrush(*theme.rgba('REGION_REF_BRUSH')),
        )
        for ln in rreg.lines:
            ln.setPen(pg.mkPen(*theme.rgba('REGION_REF_PEN')))
        rreg.setZValue(8)
        rreg.setVisible(False)
        panel.addItem(rreg)
        _ref_regions.append(rreg)

    # ── Attribute-panel rendering (live + optional locked snapshot) ──────────
    _LOCK_LITE_ALPHA = 110   # live-curve alpha when a lock is present

    def _render_attr_panels():
        """(Re)draw the five attribute panels from _data['last_curves'] and
        the frozen _data['lock'] snapshot.  The locked curves keep their
        full theme colors; the live curves render in a lighter (translucent)
        shade whenever a lock from a *different* compute is present —
        e.g. loc 00 vault sensor (full) vs loc 10 borehole (light)."""
        lc = _data.get('last_curves')
        lk = _data.get('lock')
        for panel in _all_panels:
            panel.clear()
        for i, panel in enumerate(_all_panels):
            panel.addItem(_ref_regions[i])

        def _pen(key, width, lite):
            c = pg.mkColor(theme.get(key))
            if lite:
                c.setAlpha(_LOCK_LITE_ALPHA)
            return pg.mkPen(c, width=width)

        def _plot(cs, lite):
            plot_env.plot(cs['t_d'], cs['env'],
                          pen=_pen('POL_ENVELOPE', 1.2, lite))
            plot_rad.plot(cs['attr_t'], cs['rad'],
                          pen=_pen('POL_RADIAL', 1.5, lite))
            plot_rect.plot(cs['attr_t'], cs['rect'],
                           pen=_pen('POL_RECTILINEARITY', 1.5, lite))
            plot_plan.plot(cs['attr_t'], cs['plan'],
                           pen=_pen('POL_PLANARITY', 1.5, lite))
            plot_inc.plot(cs['attr_t'], cs['inc'],
                          pen=_pen('POL_INCIDENCE', 1.5, lite))

        if lk is not None:
            _plot(lk, lite=False)
        if lc is not None and lc is not lk:
            _plot(lc, lite=(lk is not None))
        plot_rect.setYRange(0, 1, padding=0.05)
        plot_plan.setYRange(0, 1, padding=0.05)
        plot_inc.setYRange(0, 90, padding=0.05)

    # ── Compute ───────────────────────────────────────────────────────────────
    def _compute():
        # Sync window boxes from dual cursor if active
        if _st._dual_region[0] is not None:
            _dc0, _dc1 = _st._dual_region[0].getRegion()
            t0_edit.setText(_fmt_utc(_dc0))
            t1_edit.setText(_fmt_utc(_dc1))

        idx = sta_combo.currentIndex()
        if idx < 0:
            return
        _cd = sta_combo.currentData()
        if _cd is None or len(_cd) < 6:
            res_lbl.setText("No valid 3C group selected.")
            return
        sta, net, band_inst, loc, traces, codes = _cd
        if len(traces) < 3:
            res_lbl.setText("Need 3 components (Z + 2 horizontals).")
            return
        z_tr, h1_tr, h2_tr = traces

        t0 = _parse_utc(t0_edit.text())
        t1 = _parse_utc(t1_edit.text())
        t0_edit.setStyleSheet(_edit_ok if t0 is not None else _edit_bad)
        t1_edit.setStyleSheet(_edit_ok if t1 is not None else _edit_bad)
        if t0 is None or t1 is None:
            res_lbl.setText("Unparseable window time — use UTC like 2026-06-08 17:45:00.0")
            return
        if t1 <= t0:
            res_lbl.setText("Invalid window: end must be after start.")
            return

        # Ref time (blank = full-window mode)
        ref_txt = ref_combo.currentText().strip()
        ref_t = None
        if ref_txt:
            ref_t = _parse_utc(ref_txt)
            if ref_t is None:
                ref_combo.lineEdit().setStyleSheet(_edit_bad)
                res_lbl.setText("Unparseable Ref time — use UTC like 2026-06-08 18:06:32.5")
                return
        ref_combo.lineEdit().setStyleSheet(_edit_ok)

        sr = z_tr.stats.sampling_rate

        def _get_window(tr):
            t_arr = tr.times("timestamp").astype(np.float64)
            mask = (t_arr >= t0) & (t_arr <= t1)
            if mask.sum() < 10:
                return None, None
            return t_arr[mask], tr.data[mask].astype(np.float64)

        t_z, d_z = _get_window(z_tr)
        t_h1, d_h1 = _get_window(h1_tr)
        t_h2, d_h2 = _get_window(h2_tr)

        if t_z is None or t_h1 is None or t_h2 is None:
            res_lbl.setText("Window too short (need >= 10 samples on all components).")
            return

        n_min = min(len(d_z), len(d_h1), len(d_h2))
        d_z, d_h1, d_h2 = d_z[:n_min], d_h1[:n_min], d_h2[:n_min]
        t_arr = t_z[:n_min]

        # Orientation correction
        if codes[1] in ('N', '1'):
            default_hang1 = 0.0
        else:
            default_hang1 = 90.0
        if codes[2] in ('E', '2'):
            default_hang2 = 90.0
        else:
            default_hang2 = 0.0

        if orient_cb.isChecked():
            hang1, _ = _get_hang_vang(h1_tr, t0, default_hang=default_hang1)
            hang2, _ = _get_hang_vang(h2_tr, t0, default_hang=default_hang2)
        else:
            hang1 = default_hang1
            hang2 = default_hang2

        if abs(hang1) < 0.01 and abs(hang2 - 90.0) < 0.01:
            d_n, d_e = d_h1, d_h2
        else:
            d_n, d_e = _rotate_to_ne(d_h1, d_h2, hang1, hang2)
            if _DL >= 1:
                print(f"  [POLAR] {sta} orientation correction "
                      f"(rotated: {codes[1]}@{hang1:.1f}° {codes[2]}@{hang2:.1f}°)")

        # Filter — honor the selected station's effective band (per-lane
        # override else global canvas band), incl. HP/LP-only settings.
        _update_filt_lbl()
        if filter_cb.isChecked():
            fmin, fmax, _fsrc = _eff_band()
            nyq = sr / 2.0
            from scipy.signal import butter, sosfiltfilt
            sos = None
            if 0 < fmin < nyq and fmax > fmin and fmax < nyq:
                sos = butter(4, [fmin / nyq, fmax / nyq],
                             btype='band', output='sos')
            elif 0 < fmin < nyq and fmax <= 0:
                sos = butter(4, fmin / nyq, btype='highpass', output='sos')
            elif fmin <= 0 and 0 < fmax < nyq:
                sos = butter(4, fmax / nyq, btype='lowpass', output='sos')
            if sos is not None:
                try:
                    d_z = sosfiltfilt(sos, d_z)
                    d_n = sosfiltfilt(sos, d_n)
                    d_e = sosfiltfilt(sos, d_e)
                    if _DL >= 1:
                        from ..dsp import filter_label
                        print(f"  [POLAR] {sta} filtered "
                              f"{filter_label(fmin, fmax)} ({_fsrc} band)")
                except ValueError:
                    pass
            elif _DL >= 1:
                print(f"  [POLAR] {sta} no usable filter band "
                      f"({fmin}-{fmax} Hz, {_fsrc}) — raw data")

        # Demean
        d_z -= d_z.mean()
        d_n -= d_n.mean()
        d_e -= d_e.mean()

        # Headline polarization analysis: ref window when set, else full window
        rmask = None
        r0 = r1 = None
        if ref_t is not None:
            r0 = ref_t - before_spin.value()
            r1 = ref_t + after_spin.value()
            rmask = (t_arr >= r0) & (t_arr <= r1)
            if rmask.sum() < 10:
                res_lbl.setText(
                    f"Ref window {_fmt_utc(r0)} … {_fmt_utc(r1)} has only "
                    f"{int(rmask.sum())} samples inside Start–End (need ≥ 10).")
                return
            pol = _polarization_analysis(d_z[rmask], d_n[rmask], d_e[rmask])
        else:
            pol = _polarization_analysis(d_z, d_n, d_e)
        _data['pol'] = pol
        _data['ref_time'] = ref_t

        # Normalize for display
        peak = max(np.abs(d_z).max(), np.abs(d_n).max(), np.abs(d_e).max(), 1e-30)
        d_z_n = d_z / peak
        d_n_n = d_n / peak
        d_e_n = d_e / peak

        _data['t_arr'] = t_arr
        _data['d_z'] = d_z_n
        _data['d_n'] = d_n_n
        _data['d_e'] = d_e_n
        _data['sr'] = sr

        # Static hodograms show the headline window (ref if set)
        if rmask is not None:
            _data['hodo'] = (d_e_n[rmask], d_n_n[rmask], d_z_n[rmask])
        else:
            _data['hodo'] = (d_e_n, d_n_n, d_z_n)

        n_pts = len(t_arr)

        # Compute sliding-window polarization attributes vs time
        # Window length: ~1 second or 1/20 of total, whichever is larger
        win_samp = max(int(sr * 1.0), n_pts // 20, 20)
        step_samp = max(win_samp // 20, 1)   # 95% overlap
        n_windows = max(1, (n_pts - win_samp) // step_samp + 1)

        attr_t    = np.empty(n_windows)
        attr_rect = np.empty(n_windows)
        attr_plan = np.empty(n_windows)
        attr_inc  = np.empty(n_windows)

        for wi in range(n_windows):
            i0 = wi * step_samp
            i1 = min(i0 + win_samp, n_pts)
            attr_t[wi] = t_arr[(i0 + i1) // 2]   # midpoint time
            wp = _polarization_analysis(d_z[i0:i1], d_n[i0:i1], d_e[i0:i1])
            attr_rect[wi] = wp['rectilin']
            attr_plan[wi] = wp['planarity']
            attr_inc[wi]  = wp['incidence']

        # Decimate 3C traces for display
        MAX_DISPLAY = 8000
        if n_pts > MAX_DISPLAY:
            step_d = n_pts // MAX_DISPLAY
            t_d = t_arr[::step_d]
            z_d, n_d, e_d = d_z_n[::step_d], d_n_n[::step_d], d_e_n[::step_d]
        else:
            t_d = t_arr
            z_d, n_d, e_d = d_z_n, d_n_n, d_e_n

        # Total amplitude envelope
        env_d = np.sqrt(z_d**2 + n_d**2 + e_d**2)

        # Radial projection onto principal eigenvector (time-varying):
        # project each sliding window onto its local principal axis
        attr_rad = np.empty(n_windows)
        for wi in range(n_windows):
            i0 = wi * step_samp
            i1 = min(i0 + win_samp, n_pts)
            seg_e, seg_n, seg_z = d_e_n[i0:i1], d_n_n[i0:i1], d_z_n[i0:i1]
            wp = _polarization_analysis(seg_z, seg_n, seg_e)
            v = wp['eigvecs'][:, 0]  # [E, N, Z]
            # RMS of projection onto principal axis
            proj = seg_e * v[0] + seg_n * v[1] + seg_z * v[2]
            attr_rad[wi] = float(np.sqrt(np.mean(proj**2)))

        # Snapshot the displayed curves — this is what Lock freezes for
        # A/B sensor comparison (e.g. loc 00 vault STS vs loc 10 borehole).
        _data['last_curves'] = {
            't_d': t_d, 'env': env_d,
            'attr_t': attr_t, 'rad': attr_rad, 'rect': attr_rect,
            'plan': attr_plan, 'inc': attr_inc,
            'hodo': _data['hodo'],
            'eigv': pol['eigvecs'][:, 0].copy(),
            'desc': f"{net}.{sta}.{loc}".rstrip('.'),
            'win_stamp': (f"{_fmt_utc(t0)} \u2192 {_fmt_utc(t1)}  "
                          f"({t1 - t0:.1f} s)"),
            'res_stamp': (
                f"Inc {pol['incidence']:.1f}\u00b0  "
                f"Rect {pol['rectilin']:.3f}  Plan {pol['planarity']:.3f}"
                + (f"  Phase win \u2212{before_spin.value():.1f}/"
                   f"+{after_spin.value():.1f} s"
                   if ref_t is not None else "")),
        }

        _render_attr_panels()

        # Shade the ref window (gold band) on the attribute panels
        for rreg in _ref_regions:
            if ref_t is not None:
                rreg.setRegion((r0, r1))
            rreg.setVisible(ref_t is not None)

        # Set x-range to data extent
        plot_env.setXRange(t_arr[0], t_arr[-1], padding=0.02)

        # Update hodograms with the headline window (ref window if set)
        h_e, h_n, h_z = _data['hodo']
        _update_hodograms(h_e, h_n, h_z, pol)

        # First-motion 180° resolution — Z·R covariance over the headline
        # window (ref window when set, else whole record — the same samples
        # that produced pol['baz']).  For pure P, "up" pairs with "away" on
        # every half-cycle (a dilatational onset is down-and-toward), so
        # sign(Σ Z·R_θ) > 0 ⇔ θ = baz_a points AWAY from the source and the
        # back-azimuth is baz_b.  Integrating the full window matters: at
        # steep incidence the radial builds over many seconds, so short
        # onset segments are noise-dominated.
        _hm = rmask if rmask is not None else slice(None)
        baz_rad = np.radians(pol['baz'])
        zr_cov = float((d_z[_hm] * (d_e[_hm] * np.sin(baz_rad) +
                                    d_n[_hm] * np.cos(baz_rad))).sum())
        fm_arrow_a = "" if zr_cov >= 0 else "  (first motion →)"
        fm_arrow_b = "  (first motion →)" if zr_cov >= 0 else ""
        if _DL >= 1:
            print(f"  [POLAR] first-motion: zr_cov={zr_cov:.3g} "
                  f"→ arrow on {'baz_b' if zr_cov >= 0 else 'baz_a'}")

        baz_a = pol['baz']
        baz_b = (pol['baz'] + 180.0) % 360.0

        baz_a_btn.setText(f"{baz_a:.1f}°{fm_arrow_a}")
        baz_b_btn.setText(f"{baz_b:.1f}°{fm_arrow_b}")
        baz_a_btn.setEnabled(True)
        baz_b_btn.setEnabled(True)
        _data['selected_baz'] = None
        baz_a_btn.setStyleSheet(_btn_style_off)
        baz_b_btn.setStyleSheet(_btn_style_off)
        accept_btn.setEnabled(False)
        accept_btn.setToolTip(
            "Write the selected back-azimuth to the arrival table as a\n"
            "P pick at the Ref time (auth GWV_POLAR)."
            if ref_t is not None else "Set a Ref time to enable Accept BAZ")

        if ref_t is not None:
            win_desc = f"ref {_fmt_utc(ref_t)}"
        else:
            win_desc = "full window — set Ref time to enable Accept BAZ"
        _lk = _data.get('lock')
        lock_note = (f"    [locked: {_lk['desc']}]"
                     if _lk is not None and _lk is not _data['last_curves']
                     else "")
        res_lbl.setText(f"[{win_desc}]{lock_note}")
        _update_stamps()

        if _DL >= 1:
            print(f"  [POLAR] {net}.{sta} BAZ={pol['baz']:.1f}° "
                  f"Inc={pol['incidence']:.1f}° Rect={pol['rectilin']:.3f} "
                  f"Plan={pol['planarity']:.3f} [{win_desc}]")

    compute_btn.clicked.connect(_compute)

    # ── Lock / Clear Lock (A/B sensor comparison) ─────────────────────────────
    def _lock_curves():
        lc = _data.get('last_curves')
        if lc is None:
            res_lbl.setText("Nothing to lock — Compute a polarization first.")
            return
        if _data.get('lock') is lc:
            res_lbl.setText(
                f"Already locked: {lc['desc']} — Compute another channel "
                f"(e.g. a different loc code) to compare.")
            return
        _data['lock'] = lc
        res_lbl.setText(
            f"Locked: {lc['desc']} — the next Compute draws in a lighter "
            f"shade on top for comparison.")
        _update_stamps()

    def _clear_lock_curves():
        if _data.get('lock') is None:
            res_lbl.setText("No lock to clear.")
            return
        _data['lock'] = None
        _render_attr_panels()
        if _data.get('hodo') is not None:
            h_e, h_n, h_z = _data['hodo']
            _update_hodograms(h_e, h_n, h_z, _data.get('pol'))
        res_lbl.setText("Lock cleared.")
        _update_stamps()

    lock_btn.clicked.connect(_lock_curves)
    clear_lock_btn.clicked.connect(_clear_lock_curves)

    # ── Hodogram update helper ────────────────────────────────────────────────
    def _update_hodograms(d_e, d_n, d_z, pol=None):
        """Redraw hodograms with given data. All pure 2D — fast.
        A locked snapshot draws first in full color; the live motion then
        renders in a lighter shade on top (same convention as the
        attribute panels)."""
        for hp in _hodo_plots:
            hp.clear()

        lk = _data.get('lock')
        _locked = (lk is not None and lk is not _data.get('last_curves')
                   and lk.get('hodo') is not None)

        def _lite(rgba, f=0.45):
            r, g, b = rgba[:3]
            a = rgba[3] if len(rgba) > 3 else 255
            return (r, g, b, int(a * f))

        if _locked:
            lk_e, lk_n, lk_z = lk['hodo']
            lk_pen = pg.mkPen(color=theme.rgba('HODOGRAM_TRACE'), width=1.2)
            hodo_ne.plot(lk_e, lk_n, pen=lk_pen)
            hodo_zn.plot(lk_n, lk_z, pen=lk_pen)
            hodo_ze.plot(lk_e, lk_z, pen=lk_pen)
            lv = lk['eigv'] / (np.linalg.norm(lk['eigv']) + 1e-30)
            lk_ax = pg.mkPen(color=theme.rgba('HODOGRAM_AXIS'), width=2,
                             style=Qt.PenStyle.DashLine)
            hodo_ne.plot([-lv[0], lv[0]], [-lv[1], lv[1]], pen=lk_ax)
            hodo_zn.plot([-lv[1], lv[1]], [-lv[2], lv[2]], pen=lk_ax)
            hodo_ze.plot([-lv[0], lv[0]], [-lv[2], lv[2]], pen=lk_ax)

        _trace_rgba = theme.rgba('HODOGRAM_TRACE')
        _axis_rgba  = theme.rgba('HODOGRAM_AXIS')
        if _locked:
            _trace_rgba = _lite(_trace_rgba)
            _axis_rgba  = _lite(_axis_rgba)

        hodo_pen = pg.mkPen(color=_trace_rgba, width=1.2)
        hodo_ne.plot(d_e, d_n, pen=hodo_pen)
        hodo_zn.plot(d_n, d_z, pen=hodo_pen)
        hodo_ze.plot(d_e, d_z, pen=hodo_pen)

        # Start/end markers (live motion only)
        for hp, x, y in [(hodo_ne, d_e, d_n), (hodo_zn, d_n, d_z), (hodo_ze, d_e, d_z)]:
            hp.plot([x[0]], [y[0]], pen=None, symbol='o',
                    symbolBrush=(80, 140, 255), symbolSize=6)
            hp.plot([x[-1]], [y[-1]], pen=None, symbol='o',
                    symbolBrush=(255, 255, 255), symbolSize=6)

        # Principal axis (live)
        if pol is not None:
            v = pol['eigvecs'][:, 0]
            v_norm = v / (np.linalg.norm(v) + 1e-30)
            axis_pen = pg.mkPen(color=_axis_rgba, width=2,
                                style=Qt.PenStyle.DashLine)
            hodo_ne.plot([-v_norm[0], v_norm[0]], [-v_norm[1], v_norm[1]], pen=axis_pen)
            hodo_zn.plot([-v_norm[1], v_norm[1]], [-v_norm[2], v_norm[2]], pen=axis_pen)
            hodo_ze.plot([-v_norm[0], v_norm[0]], [-v_norm[2], v_norm[2]], pen=axis_pen)

    # ── BAZ selection ─────────────────────────────────────────────────────────
    def _select_baz_a():
        pol = _data.get('pol')
        if pol is None:
            return
        _data['selected_baz'] = pol['baz']
        baz_a_btn.setStyleSheet(_btn_style_on)
        baz_b_btn.setStyleSheet(_btn_style_off)
        accept_btn.setEnabled(_data.get('ref_time') is not None)

    def _select_baz_b():
        pol = _data.get('pol')
        if pol is None:
            return
        _data['selected_baz'] = (pol['baz'] + 180.0) % 360.0
        baz_b_btn.setStyleSheet(_btn_style_on)
        baz_a_btn.setStyleSheet(_btn_style_off)
        accept_btn.setEnabled(_data.get('ref_time') is not None)

    baz_a_btn.clicked.connect(_select_baz_a)
    baz_b_btn.clicked.connect(_select_baz_b)

    # ── Accept BAZ ────────────────────────────────────────────────────────────
    def _accept_baz():
        pol = _data.get('pol')
        selected = _data.get('selected_baz')
        if pol is None or selected is None:
            res_lbl.setText("Select one of the two BAZ candidates first.")
            return
        db = _st._db[0]
        if db is None:
            res_lbl.setText("No project open — open a project to save.")
            return

        idx = sta_combo.currentIndex()
        if idx < 0:
            return
        _cd = sta_combo.currentData()
        if _cd is None or len(_cd) < 6:
            return
        sta, net, band_inst, loc, traces, codes = _cd
        z_tr = traces[0]
        # Same CSS chan rule as every other pick: loc packed in (BHZ10)
        # when the station has this channel at several locations
        from ..picks import arrival_chan
        chan = arrival_chan(z_tr)
        ref_t = _data.get('ref_time')
        if ref_t is None:
            res_lbl.setText("Set a Ref time (phase onset) before accepting BAZ.")
            return

        try:
            if filter_cb.isChecked():
                _pfmin, _pfmax, _psrc = _eff_band()
                if _pfmin > 0 and _pfmax > 0:
                    _pfilt = f"BP {_pfmin:g}-{_pfmax:g} Hz 4p zp"
                elif _pfmin > 0:
                    _pfilt = f"HP {_pfmin:g} Hz 4p zp"
                elif _pfmax > 0:
                    _pfilt = f"LP {_pfmax:g} Hz 4p zp"
                else:
                    _pfilt = "unfiltered"
            else:
                _pfilt = "unfiltered"
            arid = db.add_pick(
                sta=sta, chan=chan,
                time_epoch=ref_t,
                phase='P',
                azimuth=round(selected, 1),
                delaz=-1.0,
                auth='GWV_POLAR',
                filt=_pfilt,
                state='l',
                loc=z_tr.stats.location or '',
            )
            from ..plot.canvas import set_status
            set_status(f"Polarization BAZ stored: arid={arid} BAZ={selected:.1f}° "
                       f"Rect={pol['rectilin']:.3f}")
            res_lbl.setText(f"Saved: arid={arid}  BAZ={selected:.1f}°  "
                            f"Rect={pol['rectilin']:.3f}")
        except Exception as e:
            res_lbl.setText(f"DB write failed: {e}")

    accept_btn.clicked.connect(_accept_baz)

    # ── Show ──────────────────────────────────────────────────────────────────
    dlg.show()
