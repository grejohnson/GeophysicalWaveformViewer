# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/fk_dialog.py — FK (frequency-wavenumber) beamforming analysis dialog.

Open a non-blocking FK analysis window.

Beamforms the user-selected subset of loaded traces in a selectable
time/frequency window and displays the 2-D FK power map in East/North
slowness space, with constant-velocity circles and a peak marker.
"""
from gwv.constants import dbg as _dbg
import threading

import numpy as np
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
from PySide6.QtCore import QRectF
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..dsp import _compute_fk, _is_infrasound_channel, compute_tdoa
from ..signals import _sigs_ref, connect_until_closed


def fk_dialog():
    """
    Open a non-blocking FK analysis window.

    Beamforms the user-selected subset of loaded traces in a selectable
    time/frequency window and displays the 2-D FK power map in East/North
    slowness space, with constant-velocity circles and a peak marker.
    """
    if not _st.state["unique_traces"]:
        from ..plot.canvas import set_status; set_status("FK Analysis: no data loaded.")
        return

    dlg = QDialog(_st.main_window[0])
    dlg_id = id(dlg)
    dlg.setWindowTitle("Geophysical Waveform Viewer — FK Analysis")
    from ..plot.export import install_capture
    install_capture(dlg, "fk")
    dlg.resize(660, 820)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)

    _st._fk_windows.append(dlg)

    # Register this dialog's time fields so the 'd' dual cursor can auto-update them
    _fk_updater = None   # set after t0_entry/t1_entry are created below

    def _cleanup(code):
        # fk_done is disconnected automatically via connect_until_closed
        if dlg in _st._fk_windows:
            _st._fk_windows.remove(dlg)
        if _fk_updater in _st._fk_time_updaters:
            _st._fk_time_updaters.remove(_fk_updater)

    dlg.finished.connect(_cleanup)

    mono = QFont("Arial", 12)

    def _lbl2(text):
        l = QLabel(text)
        l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    def _entry2(val, w=88):
        e = QLineEdit(str(val))
        e.setFont(mono)
        e.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 4px;")
        e.setFixedWidth(w)
        return e

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    # ── Time window row ───────────────────────────────────────────────────────
    tw_w = QWidget()
    tw_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    tw_l = QHBoxLayout(tw_w)
    tw_l.setContentsMargins(0, 0, 0, 0)
    tw_l.setSpacing(6)

    pw = _st.state.get("canvas")
    # Pre-populate from dual cursor if active, otherwise from current view
    if _st._dual_region[0] is not None:
        vt0, vt1 = _st._dual_region[0].getRegion()
    elif pw is not None:
        vt0, vt1 = pw.viewRange()[0]
    else:
        _tr0 = _st.state["unique_traces"][0]
        vt0  = float(_tr0.stats.starttime)
        vt1  = float(_tr0.stats.endtime)

    def _epoch_to_str(ep):
        return str(UTCDateTime(ep))[:19]

    tw_l.addWidget(_lbl2("Window:"))
    t0_entry = _entry2(_epoch_to_str(vt0), w=158)
    tw_l.addWidget(t0_entry)
    tw_l.addWidget(_lbl2("→"))
    t1_entry = _entry2(_epoch_to_str(vt1), w=158)
    tw_l.addWidget(t1_entry)

    use_view_btn = QPushButton("Use View")
    use_view_btn.setToolTip(
        "Set the FK time window to the currently visible canvas extent.\n"
        "The dual time-window cursor (D key) also feeds this window.")
    use_view_btn.setFont(mono)
    use_view_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:3px 8px;")

    def _use_view():
        if _st.state.get("canvas"):
            _vr2 = _st.state["canvas"].viewRange()
            t0_entry.setText(_epoch_to_str(_vr2[0][0]))
            t1_entry.setText(_epoch_to_str(_vr2[0][1]))

    use_view_btn.clicked.connect(_use_view)
    tw_l.addWidget(use_view_btn)
    tw_l.addStretch()
    outer.addWidget(tw_w)

    # Register for dual-cursor auto-update (nonlocal trick via list)
    _fk_updater_ref = [None]
    _fk_updater_ref[0] = (t0_entry, t1_entry)
    _st._fk_time_updaters.append(_fk_updater_ref[0])
    # Patch _cleanup to use the correct ref
    _fk_updater = _fk_updater_ref[0]   # noqa: F841 — read by _cleanup closure

    # ── FK parameter rows (split into two for narrower windows) ─────────────
    # Row 1: frequency and slowness parameters
    par1_w = QWidget(); par1_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    par1_l = QHBoxLayout(par1_w)
    par1_l.setContentsMargins(0, 0, 0, 0); par1_l.setSpacing(6)

    par1_l.addWidget(_lbl2("fmin (Hz):"))
    fmin_e = _entry2(f"{_st.state['freqmin']:.3g}", w=72)
    fmin_e.setToolTip(
        "Low corner of the FK bandpass.  Defaults to the canvas filter;\n"
        "pick a band where the signal is coherent across the array.")
    par1_l.addWidget(fmin_e)
    par1_l.addWidget(_lbl2("fmax (Hz):"))
    fmax_e = _entry2(f"{_st.state['freqmax']:.3g}", w=72)
    fmax_e.setToolTip(
        "High corner of the FK bandpass.  Keep the wavelength larger than\n"
        "the element spacing to avoid spatial aliasing.")
    par1_l.addWidget(fmax_e)

    _loaded_infra = any(_is_infrasound_channel(tr.stats.channel)
                        for tr in _st.state["unique_traces"])
    _default_smax = "4.0"  if _loaded_infra else "0.7"
    _default_ds   = "0.05" if _loaded_infra else "0.01"

    par1_l.addWidget(_lbl2("smax (s/km):"))
    smax_e = _entry2(_default_smax, w=60)
    smax_e.setToolTip(
        "Half-width of the slowness grid.  0.7 s/km covers seismic phases\n"
        "(teleseismic P \u2248 0.04\u20130.08 s/km); 4.0 s/km covers acoustic\n"
        "arrivals (\u2248 0.34 km/s \u2192 ~3 s/km).")
    par1_l.addWidget(smax_e)
    par1_l.addWidget(_lbl2("ds (s/km):"))
    ds_e = _entry2(_default_ds, w=60)
    ds_e.setToolTip(
        "Slowness grid step.  Grid is (2\u00b7smax/ds)\u00b2 points — finer steps\n"
        "sharpen the peak estimate but cost compute time.")
    par1_l.addWidget(ds_e)
    par1_l.addStretch()
    outer.addWidget(par1_w)

    # Row 2: uncertainty, colormap, compute
    par2_w = QWidget(); par2_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    par2_l = QHBoxLayout(par2_w)
    par2_l.setContentsMargins(0, 0, 0, 0); par2_l.setSpacing(6)

    from PySide6.QtWidgets import QCheckBox
    tdoa_cb = QCheckBox("Plot Uncertainty")
    tdoa_cb.setFont(QFont("Arial", 11))
    tdoa_cb.setStyleSheet(
        f"QCheckBox {{ color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; }}"
        f"QCheckBox::indicator {{ border: 1px solid {theme.get('BORDER_SUBTLE')}; "
        f"background: {theme.get('BG_INPUT')}; width: 13px; height: 13px; }}"
        f"QCheckBox::indicator:checked {{ background: {theme.get('ACCENT')}; }}")
    tdoa_cb.setToolTip("Overlay the 95% confidence ellipse from cross-correlation delay fitting")
    par2_l.addWidget(tdoa_cb)

    par2_l.addWidget(_lbl2("Colormap:"))
    _FK_CMAPS = ["turbo", "plasma", "magma", "viridis"]
    cm_box = QComboBox()
    cm_box.addItems(_FK_CMAPS)
    cm_box.setFont(QFont("Arial", 12))
    cm_box.setStyleSheet(
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")
    par2_l.addWidget(cm_box)

    compute_btn = QPushButton("Compute FK")
    compute_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    compute_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for('ACCENT')}; border:none; padding:4px 14px;")
    par2_l.addWidget(compute_btn)
    par2_l.addStretch()
    outer.addWidget(par2_w)

    # ── Station selector ──────────────────────────────────────────────────────
    sta_hdr_w = QWidget()
    sta_hdr_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    sta_hdr_l = QHBoxLayout(sta_hdr_w)
    sta_hdr_l.setContentsMargins(0, 2, 0, 0)
    sta_hdr_l.setSpacing(6)
    sta_hdr_l.addWidget(_lbl2("Stations for FK  (check = include):"))

    sel_all_btn  = QPushButton("All")
    sel_none_btn = QPushButton("None")
    for _sb in (sel_all_btn, sel_none_btn):
        _sb.setFont(QFont("Arial", 12))
        _sb.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 8px;")
        _sb.setFixedWidth(48)
    sta_hdr_l.addStretch()
    sta_hdr_l.addWidget(sel_all_btn)
    sta_hdr_l.addWidget(sel_none_btn)
    outer.addWidget(sta_hdr_w)

    sta_list = QListWidget()
    sta_list.setFixedHeight(110)
    sta_list.setFont(QFont("Arial", 12))
    sta_list.setStyleSheet(
        f"QListWidget {{ background:{theme.get('BG_INPUT')}; "
        f"                color:{theme.get('FG_TEXT')}; border:none; "
        "                padding:2px; }"
        "QListWidget::item { padding:1px 4px; }"
        f"QListWidget::item:selected {{ background:{theme.get('ACCENT')}; }}"
    )

    # ── Build REFSTA→[Trace] map from the site table (arrays only) ────────────
    def _has_coords(tr):
        try:
            _ = tr.stats.sac["stla"], tr.stats.sac["stlo"]
            return True
        except (AttributeError, KeyError):
            return False

    _refsta_map = {}   # (refsta, starttime_key) → list[Trace]

    _db_now = _st._db[0]
    _sta_to_refsta = {}   # element_sta → refsta_code  (from site table)
    _all_sites_cache = []
    if _db_now is not None:
        try:
            _all_sites_cache = _db_now.get_all_sites()
        except Exception as e:
            _dbg(2, f"dialogs.fk_dialog.fk_dialog swallowed: {e}")
        for _tr in _st.state["unique_traces"]:
            try:
                _epoch = float(_tr.stats.starttime)
                _s = _db_now.get_site(_tr.stats.station, _epoch)
            except Exception:
                continue
            if _s is None:
                continue
            _s_sta = (_s.get('sta') or '').strip()
            _s_ref = (_s.get('refsta') or '').strip()
            # Include refsta == sta rows: the array's center/reference element
            # legitimately references itself and must join its group.
            if _s_sta and _s_ref and _s_ref != '-':
                _sta_to_refsta[_s_sta] = _s_ref

    # Group by (refsta, rounded_starttime) so duplicates from different
    # time windows form separate groups. Pure duplicates (same station +
    # same time) are deduplicated within each group.
    from ..dsp import slot_id as _sid
    for _tr in _st.state["unique_traces"]:
        _ref = _sta_to_refsta.get(_tr.stats.station)
        if _ref:
            # Round starttime to nearest minute for grouping
            _t_key = int(float(_tr.stats.starttime) // 60)
            _grp_key = (_ref, _t_key)
            _grp = _refsta_map.setdefault(_grp_key, [])
            # Deduplicate: only one trace per station per group
            if not any(t.stats.station == _tr.stats.station for t in _grp):
                _grp.append(_tr)
        # Traces with no refsta are single (non-array) stations — FK needs an
        # array; single 3C instruments belong to the Polarization dialog.

    # A refsta "group" with one member is effectively a single station (e.g.
    # sta == refsta with no other elements loaded) — drop it from the list.
    _refsta_map = {k: v for k, v in _refsta_map.items() if len(v) >= 2}

    # Auto-compute dnorth/deast if all zero for any REFSTA group
    # refsta/dnorth/deast live on the site table (not sitechan) in CSS 3.0.
    if _refsta_map and _db_now is not None:
        for (_rname, _t_key), _elem_trs in _refsta_map.items():
            _esc = [r for r in _all_sites_cache
                    if (r.get('refsta') or '').strip() == _rname]
            if not _esc:
                continue
            # Only the center element should legitimately sit at (0, 0).
            # If >1 element has zero offsets, one or more were added after the
            # initial computation (or the group is brand new) — recompute all.
            _zero_count = sum(
                1 for r in _esc
                if abs(float(r.get('dnorth') or 0)) <= 0.001
                and abs(float(r.get('deast')  or 0)) <= 0.001
            )
            if _zero_count <= 1:
                continue
            # Collect coords from traces with SAC headers
            _elats, _elons, _etr_c = [], [], []
            for _t in _elem_trs:
                if _has_coords(_t):
                    _elats.append(_t.stats.sac['stla'])
                    _elons.append(_t.stats.sac['stlo'])
                    _etr_c.append(_t)
            if len(_elats) < 2:
                continue
            _clat = float(np.mean(_elats))
            _clon = float(np.mean(_elons))
            # Center element = closest to centroid
            _dists_c = [abs(_la - _clat) + abs(_lo - _clon)
                        for _la, _lo in zip(_elats, _elons)]
            _ci = int(np.argmin(_dists_c))
            _ctr_lat = _elats[_ci]
            _ctr_lon = _elons[_ci]
            # Update site rows (dnorth/deast are site columns)
            for _s_row in _esc:
                _s_sta2 = (_s_row.get('sta') or '').strip()
                _s_tr   = next((_t for _t in _etr_c
                                if _t.stats.station == _s_sta2), None)
                if _s_tr is None:
                    continue
                _dn = (_s_tr.stats.sac['stla'] - _ctr_lat) * 111.195
                _de = (_s_tr.stats.sac['stlo'] - _ctr_lon) * 111.195 \
                      * np.cos(np.radians(_ctr_lat))
                if _s_tr is _etr_c[_ci]:
                    _dn, _de = 0.0, 0.0
                try:
                    _db_now.update_site(
                        _s_sta2,
                        int(_s_row.get('ondate') or -1),
                        {'dnorth': round(float(_dn), 4),
                         'deast':  round(float(_de), 4)},
                    )
                except Exception as _ue:
                    print(f"  dnorth/deast auto-update {_s_sta2}: {_ue}")
            print(f"  Auto-computed dnorth/deast for {_rname} "
                  f"({len(_esc)} elements, center={_etr_c[_ci].stats.station})")

    # UserRole layout:
    #   UserRole   = Trace (element) | list[QListWidgetItem] (group header)
    #   UserRole+1 = REFSTA string
    #   UserRole+2 = True (group header) | False (element)

    # ── Add REFSTA group header + individual element items ────────────────────
    for (_rname, _t_key), _elem_trs in sorted(_refsta_map.items()):
        _any_coords = any(_has_coords(_t) for _t in _elem_trs)
        _n = len(_elem_trs)

        # Show time range in header so user can distinguish duplicate groups
        try:
            _grp_t0 = str(UTCDateTime(_t_key * 60))[:16]
        except Exception:
            _grp_t0 = ""
        _hdr_label = f"★ {_rname}  ({_n} elem · {_grp_t0})"

        grp_item = QListWidgetItem(_hdr_label)
        grp_item.setFlags(grp_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        grp_item.setCheckState(Qt.CheckState.Checked if _any_coords else Qt.CheckState.Unchecked)
        if not _any_coords:
            grp_item.setFlags(grp_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        grp_item.setData(Qt.ItemDataRole.UserRole + 1, _rname)
        grp_item.setData(Qt.ItemDataRole.UserRole + 2, True)   # marks as header
        sta_list.addItem(grp_item)

        # Individual element items — show slot_id and time for disambiguation
        _elem_items = []
        for _tr in _elem_trs:
            _hc = _has_coords(_tr)
            _s = _sid(_tr)
            _loc = _tr.stats.location or ""
            _loc_s = f".{_loc.strip()}" if _loc.strip() and _loc.strip() != "--" else ""
            label = f"    {_tr.stats.network}.{_tr.stats.station}{_loc_s}  [slot {_s}]"
            if not _hc:
                label += "  ✗ no coords"
            elem_item = QListWidgetItem(label)
            elem_item.setFlags(elem_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            elem_item.setCheckState(Qt.CheckState.Checked if _hc else Qt.CheckState.Unchecked)
            if not _hc:
                elem_item.setFlags(elem_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            elem_item.setData(Qt.ItemDataRole.UserRole,     _tr)     # single Trace
            elem_item.setData(Qt.ItemDataRole.UserRole + 1, _rname)  # which array it belongs to
            elem_item.setData(Qt.ItemDataRole.UserRole + 2, False)
            sta_list.addItem(elem_item)
            _elem_items.append(elem_item)

        # Store element item list on header for cascade toggle
        grp_item.setData(Qt.ItemDataRole.UserRole, _elem_items)

    # Single (non-array) stations are intentionally not listed — FK requires
    # an array. Explain the empty list instead of leaving it blank.
    if sta_list.count() == 0:
        _empty = QListWidgetItem(
            "No arrays loaded — load array data or set refsta in the "
            "applicable site rows.")
        _empty.setFlags(Qt.ItemFlag.NoItemFlags)
        sta_list.addItem(_empty)

    outer.addWidget(sta_list)

    # Cascade group-header check state to its element items
    _cascade_guard = [False]

    def _on_item_changed(item):
        if _cascade_guard[0]:
            return
        if not item.data(Qt.ItemDataRole.UserRole + 2):   # not a group header
            return
        elem_items = item.data(Qt.ItemDataRole.UserRole)
        if not elem_items:
            return
        _cascade_guard[0] = True
        try:
            state = item.checkState()
            for ei in elem_items:
                if ei.flags() & Qt.ItemFlag.ItemIsEnabled:
                    ei.setCheckState(state)
        finally:
            _cascade_guard[0] = False

    sta_list.itemChanged.connect(_on_item_changed)

    def _set_all(state_val):
        _cascade_guard[0] = True   # set elements directly; skip cascade
        try:
            for i in range(sta_list.count()):
                it = sta_list.item(i)
                if it.flags() & Qt.ItemFlag.ItemIsEnabled:
                    it.setCheckState(state_val)
        finally:
            _cascade_guard[0] = False

    sel_all_btn.clicked.connect(lambda: _set_all(Qt.CheckState.Checked))
    sel_none_btn.clicked.connect(lambda: _set_all(Qt.CheckState.Unchecked))

    # ── FK power map (PyQtGraph PlotWidget + ImageItem) ───────────────────────
    fk_pw = pg.PlotWidget()
    fk_pw.setBackground(theme.get('BG_CANVAS'))
    fk_pw.setMenuEnabled(False)
    fk_pw.setLabel('left',   'Sy  (North slowness)', units='s/km',
                   color=theme.get('AXIS_TEXT'), size='9pt')
    fk_pw.setLabel('bottom', 'Sx  (East slowness)',  units='s/km',
                   color=theme.get('AXIS_TEXT'), size='9pt')
    fk_pw.hideAxis('top')
    fk_pw.hideAxis('right')
    fk_pw.showGrid(x=True, y=True, alpha=0.15)
    for _s in ('left', 'bottom'):
        fk_pw.getAxis(_s).setPen(pg.mkPen(theme.get('AXIS_PEN')))
        # keep tick numbers in raw s/km — auto-SI would relabel as "ms/km",
        # which reads as milliseconds
        fk_pw.getAxis(_s).enableAutoSIPrefix(False)
        fk_pw.getAxis(_s).setTextPen(pg.mkPen(theme.get('AXIS_TEXT')))
        fk_pw.getAxis(_s).setStyle(tickFont=QFont("Arial", 12))
    fk_pw.getViewBox().setAspectLocked(True)
    outer.addWidget(fk_pw, stretch=1)

    _fk_img = pg.ImageItem()
    _fk_img.setLookupTable(
        pg.colormap.get(theme.get('FK_HEATMAP_COLORMAP')).getLookupTable(nPts=256))
    fk_pw.addItem(_fk_img)

    def _on_cm_changed(name):
        lut = pg.colormap.get(name).getLookupTable(nPts=256)
        _fk_img.setLookupTable(lut)  # immediately repaints existing image data

    cm_box.currentTextChanged.connect(_on_cm_changed)

    # Peak marker (white + cross)
    _peak_item = fk_pw.plot(
        [], [], pen=None,
        symbol='+', symbolSize=16,
        symbolPen=pg.mkPen(theme.get('FK_PEAK_OUTLINE'), width=2.0),
        symbolBrush=None,
    )
    _peak_item.setZValue(10)

    # ── Crosshair cursor: back-azimuth / slowness / speed readout ─────────────
    _ch_pen = pg.mkPen(theme.get('CURSOR_CROSSHAIR'), width=1,
                       style=Qt.PenStyle.DashLine)
    _ch_v   = pg.InfiniteLine(angle=90, movable=False, pen=_ch_pen)
    _ch_h   = pg.InfiniteLine(angle=0,  movable=False, pen=_ch_pen)
    _ch_lbl = pg.TextItem('', color=theme.get('CURSOR_CROSSHAIR'),
                          anchor=(0.0, 1.0))
    _ch_lbl.setFont(QFont("Courier", 9))
    for _chi in (_ch_v, _ch_h, _ch_lbl):
        _chi.setZValue(12)
        _chi.setVisible(False)
        fk_pw.addItem(_chi, ignoreBounds=True)

    def _on_fk_mouse(evt):
        pos = evt[0]
        vb  = fk_pw.getViewBox()
        if not vb.sceneBoundingRect().contains(pos):
            _ch_v.setVisible(False); _ch_h.setVisible(False)
            _ch_lbl.setVisible(False)
            return
        mp = vb.mapSceneToView(pos)
        sx, sy = mp.x(), mp.y()
        smag = float(np.hypot(sx, sy))
        baz  = float(np.degrees(np.arctan2(sx, sy))) % 360.0   # same as dsp peak
        txt  = f"baz {baz:.1f}\u00b0  |s| {smag:.2f} s/km"
        if smag > 1e-6:
            txt += f"  {1000.0 / smag:.0f} m/s"
        _ch_v.setPos(sx); _ch_h.setPos(sy)
        _ch_lbl.setText(txt); _ch_lbl.setPos(sx, sy)
        _ch_v.setVisible(True); _ch_h.setVisible(True); _ch_lbl.setVisible(True)

    dlg._fk_ch_proxy = pg.SignalProxy(
        fk_pw.scene().sigMouseMoved, rateLimit=30, slot=_on_fk_mouse)

    # Mutable list of overlay items — cleared and redrawn on each compute
    _overlays = []

    # Last successful FK result (for Accept)
    _last_result = [None]    # [dict | None]
    _last_window = [None]    # [(t0_ep, t1_ep)]

    # ── Result label ──────────────────────────────────────────────────────────
    res_lbl = QLabel("Select stations, set parameters, and click Compute FK.")
    res_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; padding:2px 0px;")
    res_lbl.setWordWrap(True)
    outer.addWidget(res_lbl)

    stat_lbl = QLabel("")
    stat_lbl.setFont(QFont("Arial", 12))
    stat_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    # Long single-line messages (e.g. "FK accepted … beam_….sac") must wrap —
    # otherwise they push the dialog's minimum width out after Accept.
    stat_lbl.setWordWrap(True)
    outer.addWidget(stat_lbl)

    # ── Accept FK Result ──────────────────────────────────────────────────────
    accept_w = QWidget()
    accept_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    accept_l = QHBoxLayout(accept_w)
    accept_l.setContentsMargins(0, 2, 0, 0)
    accept_l.setSpacing(6)

    # No Ref sta selector: the reference station is derived from which array's
    # elements are checked in the station list (validated at compute time).
    accept_l.addWidget(_lbl2("Phase:"))
    phase_combo = QComboBox()
    phase_combo.setToolTip(
        "Phase code stored on the arrival created by Accept FK.")
    phase_combo.setFont(QFont("Arial", 12))
    phase_combo.setStyleSheet(
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")
    from ..constants import INFRASOUND_PHASE_GROUPS, SEISMIC_PHASE_GROUPS
    from ..picks import _add_combo_header
    for _gname, _gphases in INFRASOUND_PHASE_GROUPS:
        _add_combo_header(phase_combo, f"Infra · {_gname}")
        phase_combo.addItems(_gphases)
    for _gname, _gphases in SEISMIC_PHASE_GROUPS:
        _add_combo_header(phase_combo, f"Seis · {_gname}")
        phase_combo.addItems(_gphases)
    # Default to the first selectable phase (skip the header row)
    phase_combo.setCurrentIndex(1)
    accept_l.addWidget(phase_combo)

    accept_fk_btn = QPushButton("Accept FK")
    accept_fk_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    accept_fk_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')}; "
        f"color:{theme.fg_for('SUCCESS')}; border:none; padding:4px 14px;")
    accept_fk_btn.setEnabled(False)   # enabled only after a successful compute
    accept_fk_btn.setToolTip(
        "Save FK result to DB, build beam over full trace extent, add to viewer")
    accept_l.addWidget(accept_fk_btn)
    accept_l.addStretch()
    outer.addWidget(accept_w)

    # ── Close button ──────────────────────────────────────────────────────────
    bot_w = QWidget()
    bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w)
    bot_l.setContentsMargins(0, 2, 0, 0)
    bot_l.addStretch()
    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # ── Slot: receive FK result on GUI thread ─────────────────────────────────
    def _on_fk_done(payload):
        if payload.get("dlg_id") != dlg_id:
            return
        compute_btn.setEnabled(True)
        result = payload.get("result")
        if result is None:
            stat_lbl.setText(payload.get("error", "FK computation failed."))
            return
        stat_lbl.setText("")

        power  = result["power"]            # (ns, ns)  power[i_sy, i_sx]
        s_vals = result["s_vals"]
        smax_v = result["smax"]
        ds_v   = result["ds"]

        # ImageItem: pyqtgraph expects img[col, row] = img[x, y]
        # power[i_sy, i_sx] → transpose so axis 0 = Sx (x), axis 1 = Sy (y)
        img_data = power.T.astype(np.float32)
        # Smooth for display only — doesn't affect peak detection
        try:
            from scipy.ndimage import gaussian_filter as _gf
            img_data = _gf(img_data, sigma=1.5)
        except Exception:
            pass
        vmin, vmax = float(img_data.min()), float(img_data.max())
        if vmax > vmin:
            img_data = (img_data - vmin) / (vmax - vmin)
        else:
            img_data[:] = 0
        _fk_img.setImage(img_data, autoLevels=False, levels=(0.0, 1.0))
        s0 = float(s_vals[0])
        s1 = float(s_vals[-1]) + ds_v
        _fk_img.setRect(QRectF(s0, s0, s1 - s0, s1 - s0))

        # Remove previous overlays
        for _ov in _overlays:
            fk_pw.removeItem(_ov)
        _overlays.clear()

        # Constant-apparent-velocity circles — channel-type-aware.
        # NOTE: these are TRACE (apparent) velocities across the array, not
        # celerities. Acoustic arrivals plot at >= the effective surface sound
        # speed (~330-340 m/s; down to ~310-325 in cold/upwind conditions) and
        # appear FASTER with steeper incidence — so stratospheric/thermospheric
        # returns sit on the INNER rings (360-400+), near-horizontal direct
        # arrivals near 330-340, and the outer 280-300 rings are a cold-weather
        # bracket. Anything well outside ~300 is non-acoustic (wind, gravity
        # waves). 220 only draws when smax > ~4.3 s/km.
        _ring_chan = result["traces"][0].stats.channel if result.get("traces") else ""
        if _is_infrasound_channel(_ring_chan):
            _SPEED_RINGS = [
                (220, theme.get('FK_SPEED_RING_SUBACOUSTIC')),   # sub-acoustic (noise / gravity waves)
                (300, theme.get('FK_SPEED_RING_COLD')),          # cold/upwind acoustic floor bracket
                (340, theme.get('FK_SPEED_RING_AMBIENT')),       # ~ambient sound speed
                (400, theme.get('FK_SPEED_RING_THERMO')),        # steep incidence — thermospheric returns
            ]
        else:
            _SPEED_RINGS = [
                (1500, theme.get('FK_SPEED_RING_RG')),   # Rg / slow surface
                (2000, theme.get('FK_SPEED_RING_LG')),   # Lg / surface waves
                (3500, theme.get('FK_SPEED_RING_SG')),   # Sg / Sn
                (6000, theme.get('FK_SPEED_RING_PG')),   # Pg
                (8000, theme.get('FK_SPEED_RING_PN')),   # Pn
            ]
        theta = np.linspace(0, 2.0 * np.pi, 300)
        for spd, col in _SPEED_RINGS:
            r = 1000.0 / spd    # s/km
            if r > smax_v * 1.05:
                continue
            ring = fk_pw.plot(
                r * np.cos(theta), r * np.sin(theta),
                pen=pg.mkPen(col, width=1.0, style=Qt.PenStyle.DashLine))
            ring.setZValue(5)
            _overlays.append(ring)
            ti = pg.TextItem(f"{spd} m/s", color=col, anchor=(0.5, 1.0))
            ti.setFont(QFont("Arial", 12))
            ti.setPos(0.0, r)
            ti.setZValue(6)
            fk_pw.addItem(ti)
            _overlays.append(ti)

        # Axis hairlines through origin
        for pts in [
            ([-smax_v, smax_v], [0.0, 0.0]),
            ([0.0, 0.0], [-smax_v, smax_v]),
        ]:
            hl = fk_pw.plot(pts[0], pts[1],
                            pen=pg.mkPen(theme.get('FK_AXIS_HAIRLINE'), width=0.7))
            hl.setZValue(4)
            _overlays.append(hl)

        # Peak marker
        _peak_item.setData([result["peak_sx"]], [result["peak_sy"]])

        # Result text
        baz   = result["baz_deg"]
        az    = (baz + 180.0) % 360.0
        slow  = result["slow"]
        speed = result["speed"]
        n_sta = result["n_sta"]
        n_f   = result["n_freq"]
        speed_str = (f"{speed:.0f} m/s" if speed < 1e5
                     else "∞ (zero slowness)")
        res_lbl.setText(
            f"SEAZ = {baz:.1f}°   ESAZ = {az:.1f}°   "
            f"|s| = {slow:.3f} s/km   speed ≈ {speed_str}   "
            f"({n_sta} sta · {n_f} freq bins · "
            f"{result['fmin']:.3g}–{result['fmax']:.3g} Hz)"
        )

        # ── TDOA confidence ellipse overlays ─────────────────────────────
        _tdoa = result.get("tdoa")
        if _tdoa is not None:
            a95 = _tdoa["ellipse_a95"]
            b95 = _tdoa["ellipse_b95"]
            ang = np.radians(_tdoa["ellipse_angle_deg"])
            theta = np.linspace(0, 2.0 * np.pi, 200)
            # Centre on the FK peak — the uncertainty describes the
            # measurement being displayed, not a separate estimate.
            cx = result["peak_sx"]
            cy = result["peak_sy"]

            _ELL_COLOR = theme.get('FK_ELLIPSE')   # dark gray for ellipse and label

            # 95% confidence ellipse (χ²(2)=5.991): dashed
            ex95 = a95 * np.cos(theta) * np.cos(ang) - b95 * np.sin(theta) * np.sin(ang)
            ey95 = a95 * np.cos(theta) * np.sin(ang) + b95 * np.sin(theta) * np.cos(ang)
            ell95 = fk_pw.plot(
                ex95 + cx, ey95 + cy,
                pen=pg.mkPen(_ELL_COLOR, width=1.5, style=Qt.PenStyle.DashLine))
            ell95.setZValue(11)
            _overlays.append(ell95)
            lbl95 = pg.TextItem("95%", color=_ELL_COLOR, anchor=(0.5, 1.0))
            lbl95.setFont(QFont("Arial", 11))
            lbl95.setPos(cx, cy + max(a95, b95))
            lbl95.setZValue(12)
            fk_pw.addItem(lbl95, ignoreBounds=True)
            _overlays.append(lbl95)

        _last_result[0] = result
        try:
            _last_window[0] = (
                float(UTCDateTime(t0_entry.text().strip())),
                float(UTCDateTime(t1_entry.text().strip())),
            )
        except Exception:
            _last_window[0] = None
        accept_fk_btn.setEnabled(True)

    s = _sigs_ref()
    if s: connect_until_closed(dlg, s.fk_done, _on_fk_done)

    # ── Compute button callback ───────────────────────────────────────────────
    def _compute():
        # Collect checked stations; derive refsta from their array membership
        _traces = []
        _refs = set()
        for i in range(sta_list.count()):
            it = sta_list.item(i)
            if it.data(Qt.ItemDataRole.UserRole + 2):     # skip group headers
                continue
            if it.checkState() == Qt.CheckState.Checked:
                tr = it.data(Qt.ItemDataRole.UserRole)
                if tr is not None:
                    _traces.append(tr)
                    _r = it.data(Qt.ItemDataRole.UserRole + 1)
                    if _r:
                        _refs.add(_r)

        if len(_traces) < 2:
            stat_lbl.setText("Check at least 2 stations with coordinates.")
            return
        if len(_refs) > 1:
            stat_lbl.setText(
                "Elements from multiple arrays are checked "
                f"({', '.join(sorted(_refs))}) — check one array only.")
            return
        _refsta_v = next(iter(_refs)) if _refs else ""

        try:
            t0_ep  = float(UTCDateTime(t0_entry.text().strip()))
            t1_ep  = float(UTCDateTime(t1_entry.text().strip()))
            fmin_v = float(fmin_e.text())
            fmax_v = float(fmax_e.text())
            smax_v = float(smax_e.text())
            ds_v   = float(ds_e.text())
        except Exception as exc:
            stat_lbl.setText(f"Parameter error: {exc}")
            return

        if t1_ep <= t0_ep:
            stat_lbl.setText("End time must be after start time.")
            return
        if fmax_v <= fmin_v or fmin_v < 0:
            stat_lbl.setText("Invalid frequency band.")
            return
        if smax_v <= 0 or ds_v <= 0 or ds_v >= smax_v:
            stat_lbl.setText("smax > ds > 0 required.")
            return

        _want_ellipse = tdoa_cb.isChecked()
        stat_lbl.setText(f"Computing FK for {len(_traces)} stations…")
        compute_btn.setEnabled(False)
        _id = dlg_id

        def _worker():
            s2 = _sigs_ref()
            try:
                res = _compute_fk(_traces, t0_ep, t1_ep,
                                  fmin_v, fmax_v, smax_v, ds_v)
                if res is None:
                    if s2: s2.fk_done.emit({
                        "dlg_id": _id, "result": None,
                        "error":  "Need ≥ 2 stations with lat/lon coordinates."
                    })
                else:
                    res["refsta"] = _refsta_v
                    # Run TDOA overlay if checkbox is on and method isn't
                    # already TDOA (which embeds it in the result).
                    if _want_ellipse:
                        tdoa_sol = compute_tdoa(
                            _traces, t0_ep, t1_ep, fmin_v, fmax_v)
                        if tdoa_sol is not None:
                            res["tdoa"] = tdoa_sol
                    if s2: s2.fk_done.emit({"dlg_id": _id, "result": res})
            except Exception as exc:
                if s2: s2.fk_done.emit({
                    "dlg_id": _id, "result": None, "error": str(exc)
                })

        threading.Thread(target=_worker, daemon=True).start()

    compute_btn.clicked.connect(_compute)

    # ── Accept FK callback — saves arrival + beams full trace extent ─────────────
    def _accept_fk():
        result = _last_result[0]
        if result is None:
            return

        db = _st._db[0]
        if db is None:
            stat_lbl.setText("No project open — open a project to save FK result.")
            return

        refsta  = (result.get("refsta") or "").strip()
        if not refsta:
            stat_lbl.setText("No reference station on this FK result — "
                             "recompute with array elements checked.")
            return
        phase   = phase_combo.currentText()
        window  = _last_window[0]
        t_mid   = float((window[0] + window[1]) / 2) if window else 0.0
        baz     = result["baz_deg"]
        slow    = result["slow"]
        snr     = float(result.get("snr", -1.0))
        fmin_r  = result["fmin"]
        fmax_r  = result["fmax"]
        ds_r    = result["ds"]
        traces  = result.get("traces", [])

        # Build raw copies for beam construction — the FK computation used
        # filtered traces, but the written beam must be from raw counts.
        from ..dsp import slot_id as _slot_id
        from ..state import _raw_trace_data
        raw_traces = []
        for _tr in traces:
            _rc = _tr.copy()
            _raw = _raw_trace_data.get(_slot_id(_tr))
            if _raw is not None and len(_raw) == len(_rc.data):
                _rc.data = _raw.copy()
            raw_traces.append(_rc)

        # Channel: first checked element item (skip group headers)
        chan = traces[0].stats.channel if traces else "HDF"
        for i in range(sta_list.count()):
            it = sta_list.item(i)
            if it.data(Qt.ItemDataRole.UserRole + 2):        # skip group headers
                continue
            if (it.flags() & Qt.ItemFlag.ItemIsEnabled) and it.checkState() == Qt.CheckState.Checked:
                tr = it.data(Qt.ItemDataRole.UserRole)
                if tr is not None:
                    chan = tr.stats.channel
                    break

        # ── deltim: timing resolution from bandpass = 1/(2*fmax) ──────────────
        deltim = round(1.0 / (2.0 * fmax_r), 4) if fmax_r > 0 else -1.0

        # ── delaz: angular uncertainty from FK grid spacing at measured slow ──
        # ds (s/km) / slowness (s/km) gives a dimensionless ratio → convert to °
        # Capped by ds to avoid blow-up when slow ≈ 0.
        _slow_safe = max(slow, ds_r)
        delaz = round(float(np.degrees(np.arctan(ds_r / _slow_safe))), 2)

        # ── delslo: slowness uncertainty = FK grid resolution (s/km) ─────────
        delslo = round(float(ds_r), 4)

        # ── amp & per: measured from beam data in the FK window ───────────────
        amp_val = -1.0
        per_val = -1.0
        if len(raw_traces) >= 2 and window is not None:
            try:
                sr_r = raw_traces[0].stats.sampling_rate
                peak_sx_r = result["peak_sx"]
                peak_sy_r = result["peak_sy"]
                # Use center element coordinates for delay computation
                _ctr_r = None
                for _rt in raw_traces:
                    if _rt.stats.station == refsta:
                        _ctr_r = _rt
                        break
                if _ctr_r is None:
                    _ctr_r = raw_traces[0]
                ref_lat_r = float(_ctr_r.stats.sac["stla"])
                ref_lon_r = float(_ctr_r.stats.sac["stlo"])

                # Build delay-and-sum beam over the FK window only (raw data)
                beam_win = None
                for _tr in raw_traces:
                    _dn = (_tr.stats.sac["stla"] - ref_lat_r) * 111.195
                    _de = (_tr.stats.sac["stlo"] - ref_lon_r) * 111.195 \
                          * np.cos(np.radians(ref_lat_r))
                    _delay_s = peak_sx_r * _de + peak_sy_r * _dn
                    _delay_n = int(round(_delay_s * sr_r))
                    _t_arr = _tr.times("timestamp").astype(np.float64)
                    _d_arr = _tr.data.astype(np.float64)
                    _mask  = (_t_arr >= window[0]) & (_t_arr <= window[1])
                    if _mask.sum() < 8:
                        continue
                    _seg = _d_arr[_mask].copy()
                    if _delay_n > 0:
                        _seg = np.concatenate([np.zeros(_delay_n), _seg[:-_delay_n]])
                    elif _delay_n < 0:
                        _seg = np.concatenate([_seg[-_delay_n:], np.zeros(-_delay_n)])
                    if beam_win is None:
                        beam_win = _seg.copy()
                    else:
                        _n = min(len(beam_win), len(_seg))
                        beam_win = beam_win[:_n] + _seg[:_n]

                if beam_win is not None and len(beam_win) >= 8:
                    beam_win /= len(raw_traces)

                    # Amplitude: zero-to-peak of beam in window
                    amp_val = float(np.max(np.abs(beam_win)))

                    # Period: 1 / dominant frequency from FFT of beam window
                    _spec = np.abs(np.fft.rfft(beam_win))
                    _freqs_b = np.fft.rfftfreq(len(beam_win), d=1.0 / sr_r)
                    _band = (_freqs_b >= fmin_r) & (_freqs_b <= fmax_r)
                    if _band.sum() > 0:
                        _f_dom = float(_freqs_b[_band][np.argmax(_spec[_band])])
                        per_val = round(1.0 / _f_dom, 4) if _f_dom > 0 else -1.0
            except Exception as _ae:
                print(f"  amp/per computation failed: {_ae}")

        # ── Adopt an existing analyst pick inside the FK window ──────────────
        # If the analyst picked this phase first (on refsta or any element of
        # the beamed array) and the FK window contains that pick, enrich THAT
        # arrival with the FK measurement instead of minting a duplicate —
        # the analyst's timing is kept (better than the window midpoint).
        _adopt_pk = None
        if window is not None:
            _fk_stas = {t.stats.station for t in traces} | {refsta}
            _cands = [p for p in _st._db_picks
                      if p.get('arid') is not None
                      and p.get('phase') == phase
                      and p.get('sta') in _fk_stas
                      and window[0] <= p['time'] <= window[1]]
            if len(_cands) == 1:
                _adopt_pk = _cands[0]
            elif len(_cands) > 1:
                # Multiple picks in the window — let the analyst choose which
                # one the FK result should be attached to.
                from PySide6.QtWidgets import QInputDialog
                from obspy import UTCDateTime as _UTCc
                _cands.sort(key=lambda p: p['time'])
                _labels = [
                    f"arid {p['arid']}  ·  {p['sta']}  {p.get('phase', '?')}  ·  "
                    f"{_UTCc(p['time']).strftime('%H:%M:%S.%f')[:-4]}"
                    for p in _cands
                ]
                _NEW = "New arrival at window center (adopt none)"
                _labels.append(_NEW)
                _choice, _ok = QInputDialog.getItem(
                    dlg, "Multiple picks in FK window",
                    f"{len(_cands)} '{phase}' picks lie inside the FK window.\n"
                    "Choose which pick receives this FK measurement:",
                    _labels, 0, False)
                if not _ok:
                    stat_lbl.setText("Accept cancelled.")
                    return
                if _choice != _NEW:
                    _adopt_pk = _cands[_labels.index(_choice)]
            if _adopt_pk is not None:
                print(f"  [FK-ACCEPT] adopting existing pick arid="
                      f"{_adopt_pk['arid']} {_adopt_pk['sta']} {phase} "
                      f"t={_adopt_pk['time']:.3f}")
        arr_time = _adopt_pk['time'] if _adopt_pk else t_mid

        # Write arrival to DB
        try:
            arid = db.accept_fk_result(
                refsta     = refsta,
                chan       = chan,
                time_epoch = arr_time,
                azimuth    = baz,
                delaz      = delaz,
                slow       = slow,
                delslo     = delslo,
                snr        = snr,
                amp        = amp_val,
                per        = per_val,
                deltim     = deltim,
                phase      = phase,
                arid       = _adopt_pk['arid'] if _adopt_pk else None,
            )
        except Exception as exc:
            stat_lbl.setText(f"DB write failed: {exc}")
            return

        _snr_str = f"  SNR={snr:.1f}" if snr > 0 else ""
        msg = (f"FK accepted  (ARID {arid}  ·  SEAZ={baz:.1f}°±{delaz:.1f}°  "
               f"slow={slow:.3f} s/km  deltim={deltim:.3f} s{_snr_str})")

        # Build beam over full overlapping trace extent (raw data)
        print(f"  [FK-ACCEPT] raw_traces={len(raw_traces)} refsta={refsta} chan={chan}")
        if len(raw_traces) >= 2:
          try:
            from obspy import Trace as _Trace, UTCDateTime as _UTC, Stream as _Stream

            peak_sx = result["peak_sx"]
            peak_sy = result["peak_sy"]
            sr = raw_traces[0].stats.sampling_rate

            # Use center element (refsta) coordinates, not array mean
            _center = None
            for _rt in raw_traces:
                if _rt.stats.station == refsta:
                    _center = _rt
                    break
            if _center is None:
                _center = raw_traces[0]

            ref_lat = float(_center.stats.sac["stla"])
            ref_lon = float(_center.stats.sac["stlo"])

            # Common overlapping window across all element traces
            t0_beam = max(float(tr.stats.starttime) for tr in raw_traces)
            t1_beam = min(float(tr.stats.endtime)   for tr in raw_traces)

            stacked = None
            n_used  = 0
            for tr in raw_traces:
                sta_lat    = tr.stats.sac["stla"]
                sta_lon    = tr.stats.sac["stlo"]
                dn_km      = (sta_lat - ref_lat) * 111.195
                de_km      = (sta_lon - ref_lon) * 111.195 * np.cos(np.radians(ref_lat))
                delay_s    = peak_sx * de_km + peak_sy * dn_km
                delay_samp = int(round(delay_s * sr))
                sub  = tr.copy()
                sub.trim(_UTC(t0_beam), _UTC(t1_beam), pad=True, fill_value=0.0)
                data = sub.data.astype(np.float64)
                if delay_samp > 0:
                    data = np.concatenate([np.zeros(delay_samp), data[:-delay_samp]])
                elif delay_samp < 0:
                    data = np.concatenate([data[-delay_samp:], np.zeros(-delay_samp)])
                if stacked is None:
                    stacked = data.copy()
                else:
                    _n = min(len(stacked), len(data))
                    stacked = stacked[:_n] + data[:_n]
                n_used += 1

            if stacked is not None and n_used > 0:
                stacked /= n_used

                beam_tr = _Trace(data=stacked)
                beam_tr.stats.station       = refsta
                beam_tr.stats.channel       = chan
                beam_tr.stats.sampling_rate = sr
                beam_tr.stats.starttime     = _UTC(t0_beam)
                beam_tr.stats.network       = _center.stats.network
                beam_tr.stats.location      = ""
                beam_tr.stats._is_fk_beam   = True
                # Copy SAC metadata from center element
                beam_tr.stats.sac = dict(getattr(_center.stats, 'sac', {}))
                beam_tr.stats.sac["stla"] = ref_lat
                beam_tr.stats.sac["stlo"] = ref_lon
                for _k, _sk in [("event_lat", "evla"), ("event_lon", "evlo")]:
                    _v = _st.state.get(_k)
                    if _v is not None:
                        beam_tr.stats.sac[_sk] = float(_v)
                # o is relative to the SAC reference time (the centre
                # element's nz*, kept by ObsPy on write) — not absolute
                if _st.state.get("event_time") is not None:
                    from ..datasources.sac import sac_origin_offset
                    beam_tr.stats.sac["o"] = sac_origin_offset(
                        beam_tr, _st.state["event_time"])

                # Write SAC beam file directly from already-computed beam_tr
                beam_path = None
                try:
                    import os as _os
                    proj = _st._project[0]
                    if proj is not None:
                        _beam_dir = _os.path.join(proj.path, "beams")
                        _os.makedirs(_beam_dir, exist_ok=True)
                    else:
                        import tempfile
                        _beam_dir = tempfile.gettempdir()
                    _UTC2 = _UTC
                    _t_str = _UTC2(t0_beam).strftime("%Y%m%dT%H%M%S")
                    _fname = f"beam_{refsta}_{chan}_{phase}_arid{arid}_{_t_str}.sac"
                    beam_path = _os.path.join(_beam_dir, _fname)
                    beam_tr.write(beam_path, format="SAC")
                except Exception as _be:
                    print(f"  Beam SAC write failed: {_be}")

                # ── Clone CSS metadata from center element for the beam station ──
                # Create site, sitechan, sensor, instrument rows for refsta
                # (e.g., I53US) by copying from the center element (e.g., I53H1)
                # at the beam's epoch. This ensures PSD response removal works.
                _ctr_sta = _center.stats.station
                try:
                    _beam_epoch = float(beam_tr.stats.starttime)
                    _ctr_site = db.get_site(_ctr_sta, _beam_epoch)
                    if _ctr_site:
                        # Site row for beam station
                        _ondate = _ctr_site.get('ondate', -1)
                        _offdate = _ctr_site.get('offdate', 2286324)
                        db.import_site([{
                            'sta': refsta, 'ondate': _ondate,
                            'offdate': _offdate,
                            'lat': ref_lat, 'lon': ref_lon,
                            'elev': _ctr_site.get('elev', 0.0),
                            'staname': refsta,
                            'statype': 'ar',
                            'refsta': refsta,
                            'dnorth': 0.0, 'deast': 0.0,
                        }])
                        # Sitechan row
                        db.import_sitechan([{
                            'sta': refsta, 'chan': chan,
                            'ondate': _ondate, 'offdate': _offdate,
                            'ctype': 'n', 'edepth': 0.0,
                            'hang': -1.0, 'vang': -1.0,
                            'descrip': f"FK beam {refsta}.{chan}",
                        }])

                    # Clone sensor + instrument from center element
                    # Center element's sensor row covering the beam epoch
                    # (else any epoch) and its instrument — all via db.py
                    _ctr_sensor = db.get_sensor_at(_ctr_sta, chan, _beam_epoch)
                    _ctr_inst = (db.get_instrument(_ctr_sensor['inid'])
                                 if _ctr_sensor else None)
                    if _ctr_sensor:
                        # Always rewrite the response XML with the beam
                        # station code so ObsPy can match it.
                        import os as _os2
                        _beam_xml_written = False
                        _resp_ddir = _resp_dfile = '-'
                        if _ctr_inst:
                            _resp_ddir = _ctr_inst.get('dir') or '-'
                            _resp_dfile = _ctr_inst.get('dfile') or '-'
                            if _resp_ddir != '-' and _resp_dfile != '-':
                                _src_xml = _os2.path.join(_resp_ddir, _resp_dfile)
                                if _os2.path.exists(_src_xml):
                                    _jdate_str = _UTC(t0_beam).strftime("%Y%j")
                                    _beam_xml = f"IM.{refsta}..{chan}.{_jdate_str}.xml"
                                    _beam_xml_path = _os2.path.join(
                                        _resp_ddir, _beam_xml)
                                    try:
                                        from obspy import read_inventory as _read_inv
                                        _src_inv = _read_inv(_src_xml)
                                        for _n in _src_inv.networks:
                                            for _s in _n.stations:
                                                _s.code = refsta
                                                _s.latitude = ref_lat
                                                _s.longitude = ref_lon
                                        _src_inv.write(_beam_xml_path,
                                                       format="STATIONXML")
                                        _beam_xml_written = True
                                        _resp_dfile = _beam_xml
                                        print(f"  [FK-ACCEPT] wrote response XML: {_beam_xml}")
                                    except Exception as _xml_exc:
                                        print(f"  [FK-ACCEPT] XML rewrite failed: {_xml_exc}")

                        # Beam sensor already there?
                        _beam_sensor = db.find_sensor(refsta, chan,
                                                      _ctr_sensor['time'])
                        if not _beam_sensor and _ctr_inst:
                            _new_inid = db.add_instrument_and_sensor(
                                dict(insname=_ctr_inst.get('insname') or refsta,
                                     instype=_ctr_inst.get('instype') or 'infr',
                                     band=_ctr_inst.get('band') or '-',
                                     digital='y',
                                     samprate=_ctr_inst.get('samprate') or sr,
                                     ncalib=_ctr_inst.get('ncalib') or -1.0,
                                     ncalper=_ctr_inst.get('ncalper') or -1.0,
                                     dir=_resp_ddir if _beam_xml_written else '-',
                                     dfile=_resp_dfile if _beam_xml_written else '-'),
                                dict(sta=refsta, chan=chan,
                                     time=_ctr_sensor['time'],
                                     endtime=_ctr_sensor['endtime'],
                                     chanid=-1,
                                     jdate=_ctr_sensor.get('jdate') or -1,
                                     tshift=0.0, instant='y'))
                            print(f"  [FK-ACCEPT] cloned metadata {_ctr_sta}\u2192{refsta}: "
                                  f"inid={_new_inid} ncalib={_ctr_inst.get('ncalib')}")
                        elif _beam_sensor:
                            # Point the beam instrument at the rewritten XML
                            if _beam_xml_written and _ctr_inst:
                                db.update_instrument(_beam_sensor['inid'],
                                                     {'dir': _resp_ddir,
                                                      'dfile': _resp_dfile})
                            print(f"  [FK-ACCEPT] sensor {refsta}.{chan} exists, XML updated")
                    else:
                        print(f"  [FK-ACCEPT] no sensor found for center {_ctr_sta}.{chan}")

                except Exception as _meta_exc:
                    print(f"  [FK-ACCEPT] metadata clone failed: {_meta_exc}")

                # Add beam station to in-memory inventory so response removal
                # works — OUTSIDE the CSS-db try block so a db hiccup above
                # can't silently skip it.
                if _st._inventory[0] is not None:
                    try:
                        _inv = _st._inventory[0]
                        # Find center element's inventory entry
                        _ctr_net = _center.stats.network
                        _ctr_inv = _inv.select(
                            network=_ctr_net, station=_ctr_sta, channel=chan)
                        if _ctr_inv.networks:
                            import copy
                            _beam_net = copy.deepcopy(_ctr_inv.networks[0])
                            for _s in _beam_net.stations:
                                _s.code = refsta
                                _s.latitude = ref_lat
                                _s.longitude = ref_lon
                            from ..dsp import merge_inventory as _mi
                            _st._inventory[0] = _mi(
                                _st._inventory[0],
                                _ctr_inv.__class__(networks=[_beam_net]))
                            print(f"  [FK-ACCEPT] added {refsta} to in-memory inventory")
                    except Exception as _inv_exc:
                        print(f"  [FK-ACCEPT] inventory clone failed: {_inv_exc}")

                # Add beam to unique_traces — remove only a PREVIOUS beam
                # for the SAME refsta AND same epoch (overlapping time range),
                # keep beams from other epochs and all array elements.
                from ..dsp import build_unique_traces as _but, slot_id as _sid
                _old_beam_sids = set()
                _existing = []
                for t in _st.state["unique_traces"]:
                    if (getattr(t.stats, '_is_fk_beam', False)
                            and t.stats.station == refsta
                            and float(t.stats.starttime) == t0_beam):
                        _old_beam_sids.add(_sid(t))
                    else:
                        _existing.append(t)
                _st.state["unique_traces"] = _but(
                    _Stream(_existing + [beam_tr]))
                # Invalidate cache for removed old beam slots
                if _old_beam_sids:
                    _st.state["cache"] = {
                        k: v for k, v in _st.state["cache"].items()
                        if k[0] not in _old_beam_sids}
                # Register raw data for the beam so process_trace works
                from ..dsp import slot_id as _beam_sid
                _bsid = _beam_sid(beam_tr)
                _st._raw_trace_data[_bsid] = beam_tr.data.copy()
                if beam_path:
                    beam_tr._file_path = beam_path
                    _st._sac_file_map[_bsid] = beam_path

                # Expand visible lanes and n_show to include the new beam trace
                from ..constants import MAX_VISIBLE_LANES
                n_total = len(_st.state["unique_traces"])
                _st.state["n_show"] = max(_st.state.get("n_show", 9999), n_total)
                _st.VISIBLE_LANES = min(n_total, MAX_VISIBLE_LANES)
                # Update the visible-lanes dropdown in the toolbar
                from ..app import _update_lanes_combo
                _update_lanes_combo()
                # Clear cache so the beam gets processed on next refresh.
                # Re-arm the pending scale flag so the last normalization
                # mode is reapplied automatically once traces re-cache —
                # otherwise the analyst has to click Normalize Amp again.
                _st.state["cache"] = {}
                if _st.state.get("_last_scale_mode") == "equalize":
                    _st.state["_pending_equalize_waveforms"] = True
                elif _st.state.get("_last_scale_mode") == "relative":
                    _st.state["_pending_scale_waveforms"] = True
                from ..plot.canvas import build_figure as _bf, redraw as _redraw
                # preserve_scroll: keep the analyst's place in the trace list
                _bf(preserve_scroll=True)
                _redraw()
                # Tell subscribers the trace list changed — without this the
                # PSD dialog's Channel combo (and predictions, etc.) never
                # learned about the new beam trace.
                from ..signals import _sigs_ref as _sr
                _s = _sr()
                if _s:
                    _s.traces_changed.emit("append")

                # Render the accepted arrival as a pick on the new beam lane
                # so the analyst measures THIS arid — without it the arrival
                # was invisible, got re-picked manually, and the amplitude
                # ended up tied to a blank duplicate arid.
                try:
                    from ..picks import _draw_pick, _remove_pick_items
                    _deltim_v = deltim if deltim > 0 else -1.0
                    _pk = next((p for p in _st._db_picks
                                if p.get('arid') == arid), None)
                    if _pk is None:
                        _pk = {
                            'sta':         refsta,
                            'chan':        chan,
                            'time':        arr_time,
                            'phase':       phase,
                            'uncertainty': deltim if deltim > 0 else None,
                            'deltim':      _deltim_v,
                            'lane_idx':    None,
                            'slot_id':     _bsid,
                            'arid':        arid,
                        }
                        _st._db_picks.append(_pk)
                    else:
                        # Adopted pick / re-accept — re-station to the beam
                        # and move the marker onto the beam lane.  Time is
                        # arr_time: the analyst's pick time when adopted.
                        _remove_pick_items(_pk)
                        _pk.update({'sta': refsta, 'chan': chan,
                                    'time': arr_time, 'phase': phase,
                                    'slot_id': _bsid, 'deltim': _deltim_v,
                                    'uncertainty': deltim if deltim > 0 else None})
                    _draw_pick(_pk)
                    from ..signals import _sigs_ref as _fk_sigs
                    _fk_s = _fk_sigs()
                    if _fk_s:
                        _fk_s.arrivals_changed.emit()
                except Exception as _pk_exc:
                    print(f"  [FK-ACCEPT] pick render failed: {_pk_exc}")

                _per_str = f"  per={per_val:.2f} s" if per_val > 0 else ""
                msg = (f"FK accepted  (ARID {arid}  ·  SEAZ={baz:.1f}°±{delaz:.1f}°  "
                       f"slow={slow:.3f} s/km  deltim={deltim:.3f} s  "
                       f"SNR={snr:.1f}  amp={amp_val:.3g}{_per_str}  "
                       f"·  {n_used} elements beamed)")
                if beam_path:
                    msg += f"  →  {_os.path.basename(beam_path)}"
                print(f"  [FK-ACCEPT] beam built: {n_used} elements, {len(stacked)} samples, station={refsta}")
            else:
                print(f"  [FK-ACCEPT] beam stacking failed: stacked={stacked is not None} n_used={n_used}")
          except Exception as _beam_exc:
            import traceback
            print(f"  [FK-ACCEPT] BEAM BUILD ERROR: {_beam_exc}")
            traceback.print_exc()
        else:
            print(f"  [FK-ACCEPT] skipped beam: raw_traces={len(raw_traces)} < 2")

        stat_lbl.setText(msg)
        accept_fk_btn.setEnabled(False)

    accept_fk_btn.clicked.connect(_accept_fk)

    dlg.show()
    dlg.raise_()
    dlg.activateWindow()


# ── Module-level helper ────────────────────────────────────────────────────────

def _write_beam_sac(result: dict, window, refsta: str, chan: str,
                    phase: str, arid: int) -> str | None:
    """
    Build a beamformed trace from the FK result and write it as a SAC file.

    The beam is constructed by aligning each trace to the best-fit plane wave
    (delay = dot(s_vec, r_vec)) and stacking.  Returns the output file path,
    or None if there are too few traces.
    """
    import os
    import numpy as np
    from obspy import Trace, UTCDateTime

    traces   = result.get("traces", [])    # list of obspy Trace with sac coords
    peak_sx  = result["peak_sx"]           # s/km East component
    peak_sy  = result["peak_sy"]           # s/km North component
    if len(traces) < 2:
        return None

    # Reference station position (first trace with SAC headers)
    ref_lat, ref_lon = None, None
    for tr in traces:
        try:
            ref_lat = tr.stats.sac["stla"]
            ref_lon = tr.stats.sac["stlo"]
            if tr.stats.station == refsta:
                break
        except (AttributeError, KeyError):
            continue
    if ref_lat is None:
        return None

    t0, t1 = window if window else (float(traces[0].stats.starttime),
                                     float(traces[0].stats.endtime))
    sr = traces[0].stats.sampling_rate

    # Align and stack
    stacked = None
    n_used  = 0
    for tr in traces:
        try:
            sta_lat = tr.stats.sac["stla"]
            sta_lon = tr.stats.sac["stlo"]
        except (AttributeError, KeyError):
            continue
        # Approximate north/east offsets in km
        dn_km = (sta_lat - ref_lat) * 111.195
        de_km = (sta_lon - ref_lon) * 111.195 * np.cos(np.radians(ref_lat))
        delay_s = peak_sx * de_km + peak_sy * dn_km   # positive = lag
        delay_samp = int(round(delay_s * sr))

        sub = tr.copy()
        sub.trim(UTCDateTime(t0), UTCDateTime(t1), pad=True, fill_value=0.0)
        data = sub.data.astype(np.float64)
        if delay_samp > 0:
            data = np.concatenate([np.zeros(delay_samp), data[:-delay_samp]])
        elif delay_samp < 0:
            data = np.concatenate([data[-delay_samp:], np.zeros(-delay_samp)])
        if stacked is None:
            stacked = data
        else:
            n = min(len(stacked), len(data))
            stacked = stacked[:n] + data[:n]
        n_used += 1

    if stacked is None or n_used == 0:
        return None

    stacked /= n_used

    beam_tr = Trace(data=stacked)
    beam_tr.stats.station     = refsta
    beam_tr.stats.channel     = chan
    beam_tr.stats.sampling_rate = sr
    beam_tr.stats.starttime   = UTCDateTime(t0)
    beam_tr.stats.network     = ""
    beam_tr.stats.location    = ""

    # Write to project beam directory if project open
    from .. import state as _st2
    proj = _st2._project[0]
    if proj is not None:
        beam_dir = os.path.join(proj.path, "beams")
        os.makedirs(beam_dir, exist_ok=True)
    else:
        import tempfile
        beam_dir = tempfile.gettempdir()

    t_str    = UTCDateTime(t0).strftime("%Y%m%dT%H%M%S")
    fname    = f"beam_{refsta}_{chan}_{phase}_arid{arid}_{t_str}.sac"
    out_path = os.path.join(beam_dir, fname)
    beam_tr.write(out_path, format="SAC")
    return out_path
