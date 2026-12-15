# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/fk_trend_dialog.py — FK Trend (back-azimuth / slowness vs. time) dialog.

Non-blocking FK Trend window: slides a time window across the selected period
and plots back-azimuth and slowness as a function of time (FK peak picking).
Uses ObsPy array_processing() on a background thread.
"""
import threading

from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..signals import _sigs_ref, connect_until_closed


def fk_trend_dialog():
    """
    Non-blocking FK Trend window: slides a time window across the selected period
    and plots back-azimuth and slowness as a function of time (FK peak picking).
    Uses ObsPy array_processing() on a background thread.
    """
    if not _st.state["unique_traces"]:
        from ..plot.canvas import set_status; set_status("Load data before opening FK Trend.")
        return

    _st._fk_trend_dlg_counter[0] += 1
    dlg_id = _st._fk_trend_dlg_counter[0]

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — FK Trend")
    from ..plot.export import install_capture
    install_capture(dlg, "fk_trend")
    dlg.resize(900, 680)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    mono  = QFont("Arial", 12)
    mono9 = QFont("Arial", 12)

    def _lbl(txt):
        l = QLabel(txt); l.setFont(mono9)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    def _entry(default, w=158):
        e = QLineEdit(default); e.setFont(mono9); e.setFixedWidth(w)
        e.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 5px;")
        return e

    # ── Time window ───────────────────────────────────────────────────────────
    tw_w = QWidget(); tw_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    tw_l = QHBoxLayout(tw_w); tw_l.setContentsMargins(0,0,0,0); tw_l.setSpacing(6)
    pw = _st.state.get("canvas")
    if _st._dual_region[0] is not None:
        _dr0, _dr1 = _st._dual_region[0].getRegion()
    elif pw:
        _dr0, _dr1 = pw.viewRange()[0]
    else:
        _dr0 = float(_st.state["unique_traces"][0].stats.starttime)
        _dr1 = float(_st.state["unique_traces"][0].stats.endtime)
    _ep2s = lambda ep: str(UTCDateTime(ep))[:19]
    tw_l.addWidget(_lbl("Start (UTC):"))
    t0_entry = _entry(_ep2s(_dr0))
    tw_l.addWidget(t0_entry)
    tw_l.addWidget(_lbl("End (UTC):"))
    t1_entry = _entry(_ep2s(_dr1))
    tw_l.addWidget(t1_entry)
    use_view_btn = QPushButton("Use View")
    use_view_btn.setFont(mono9)
    use_view_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:3px 8px;")
    def _use_view():
        if _st.state.get("canvas"):
            _vr = _st.state["canvas"].viewRange()[0]
            t0_entry.setText(_ep2s(_vr[0])); t1_entry.setText(_ep2s(_vr[1]))
    use_view_btn.clicked.connect(_use_view)
    use_view_btn.setToolTip("Set the time range to the currently visible canvas extent.")
    tw_l.addWidget(use_view_btn)
    tw_l.addStretch()
    outer.addWidget(tw_w)

    # ── Parameters ────────────────────────────────────────────────────────────
    par_w = QWidget(); par_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    par_l = QHBoxLayout(par_w); par_l.setContentsMargins(0,0,0,0); par_l.setSpacing(6)
    par_l.addWidget(_lbl("fmin (Hz):"))
    fmin_e = _entry(f"{_st.state['freqmin']:.3g}", w=70)
    par_l.addWidget(fmin_e)
    par_l.addWidget(_lbl("fmax (Hz):"))
    fmax_e = _entry(f"{_st.state['freqmax']:.3g}", w=70)
    par_l.addWidget(fmax_e)
    par_l.addWidget(_lbl("Win (s):"))
    win_e  = _entry("30", w=60)
    win_e.setToolTip(
        "Sliding FK window length.  Shorter windows track rapid\n"
        "back-azimuth changes; longer windows stabilize the estimate.")
    par_l.addWidget(win_e)
    par_l.addWidget(_lbl("Overlap:"))
    ovlp_e = _entry("0.5", w=55)
    ovlp_e.setToolTip(
        "Fractional window overlap (0\u20130.9).  0.5 = 50% \u2014 each window\n"
        "advances by half its length.")
    par_l.addWidget(ovlp_e)
    from ..dsp import _is_infrasound_channel
    _loaded_infra = any(_is_infrasound_channel(tr.stats.channel)
                        for tr in _st.state["unique_traces"])
    _default_smax = "4.0" if _loaded_infra else "0.7"
    _default_ds   = "0.1" if _loaded_infra else "0.02"

    par_l.addWidget(_lbl("smax (s/km):"))
    smax_e = _entry(_default_smax, w=60)
    smax_e.setToolTip(
        "Half-width of the slowness grid per window.  0.7 s/km covers\n"
        "seismic phases; 4.0 s/km covers acoustic arrivals.")
    par_l.addWidget(smax_e)
    par_l.addWidget(_lbl("ds:"))
    ds_e   = _entry(_default_ds, w=55)
    ds_e.setToolTip(
        "Slowness grid step (s/km).  Coarser than single-window FK by\n"
        "default \u2014 the grid is evaluated once per sliding window.")
    par_l.addWidget(ds_e)
    compute_btn = QPushButton("Compute Trend")
    compute_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    compute_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for('ACCENT')}; border:none; padding:4px 14px;")
    compute_btn.setToolTip(
        "Run FK in overlapping sliding windows across the time range and\n"
        "plot back-azimuth, slowness, and beam power versus time.")
    par_l.addWidget(compute_btn)
    par_l.addStretch()
    outer.addWidget(par_w)

    # ── Station selector (grouped by REFSTA + time, matching FK dialog) ─────
    sta_hdr_w = QWidget(); sta_hdr_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    sta_hdr_l = QHBoxLayout(sta_hdr_w)
    sta_hdr_l.setContentsMargins(0,2,0,0); sta_hdr_l.setSpacing(6)
    sta_hdr_l.addWidget(_lbl("Stations for FK Trend  (check = include):"))
    sel_all_btn  = QPushButton("All");  sel_none_btn = QPushButton("None")
    for _sb in (sel_all_btn, sel_none_btn):
        _sb.setFont(mono9)
        _sb.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 8px;")
        _sb.setFixedWidth(48)
    sta_hdr_l.addStretch()
    sta_hdr_l.addWidget(sel_all_btn); sta_hdr_l.addWidget(sel_none_btn)
    outer.addWidget(sta_hdr_w)

    sta_list = QListWidget()
    sta_list.setFixedHeight(110)
    sta_list.setFont(mono9)
    sta_list.setStyleSheet(
        f"QListWidget{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.get('FG_TEXT')};border:none;padding:2px;}}"
        "QListWidget::item{padding:1px 4px;}"
        f"QListWidget::item:selected{{background:{theme.get('ACCENT')};}}")

    from ..dsp import slot_id as _sid

    def _has_coords(tr):
        try:
            _ = tr.stats.sac["stla"], tr.stats.sac["stlo"]
            return True
        except (AttributeError, KeyError):
            return False

    # Build REFSTA groups (same logic as FK dialog — arrays only)
    _refsta_map = {}   # (refsta, t_key) → [Trace]
    _db_now = _st._db[0]
    _sta_to_refsta = {}
    if _db_now is not None:
        try:
            for _tr in _st.state["unique_traces"]:
                try:
                    _s = _db_now.get_site(_tr.stats.station,
                                          float(_tr.stats.starttime))
                except Exception:
                    continue
                if _s is None:
                    continue
                _s_sta = (_s.get('sta') or '').strip()
                _s_ref = (_s.get('refsta') or '').strip()
                # Include refsta == sta rows: the array's center/reference
                # element legitimately references itself.
                if _s_sta and _s_ref and _s_ref != '-':
                    _sta_to_refsta[_s_sta] = _s_ref
        except Exception:
            pass

    for _tr in _st.state["unique_traces"]:
        _ref = _sta_to_refsta.get(_tr.stats.station)
        if _ref:
            _t_key = int(float(_tr.stats.starttime) // 60)
            _grp = _refsta_map.setdefault((_ref, _t_key), [])
            if not any(t.stats.station == _tr.stats.station for t in _grp):
                _grp.append(_tr)
        # Traces with no refsta are single (non-array) stations — not listed.

    # A refsta "group" with one member is effectively a single station — drop.
    _refsta_map = {k: v for k, v in _refsta_map.items() if len(v) >= 2}

    # Add grouped entries
    for (_rname, _t_key), _elem_trs in sorted(_refsta_map.items()):
        _any_coords = any(_has_coords(_t) for _t in _elem_trs)
        _n = len(_elem_trs)
        try:
            _grp_t0 = str(UTCDateTime(_t_key * 60))[:16]
        except Exception:
            _grp_t0 = ""

        grp_item = QListWidgetItem(f"★ {_rname}  ({_n} elem · {_grp_t0})")
        grp_item.setFlags(grp_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        grp_item.setCheckState(Qt.CheckState.Checked if _any_coords else Qt.CheckState.Unchecked)
        if not _any_coords:
            grp_item.setFlags(grp_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        grp_item.setData(Qt.ItemDataRole.UserRole + 1, _rname)
        grp_item.setData(Qt.ItemDataRole.UserRole + 2, True)
        sta_list.addItem(grp_item)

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
            elem_item.setData(Qt.ItemDataRole.UserRole,     _tr)
            elem_item.setData(Qt.ItemDataRole.UserRole + 1, _rname)
            elem_item.setData(Qt.ItemDataRole.UserRole + 2, False)
            sta_list.addItem(elem_item)
            _elem_items.append(elem_item)

        grp_item.setData(Qt.ItemDataRole.UserRole, _elem_items)

    # Single (non-array) stations are intentionally not listed — FK requires
    # an array. Explain the empty list instead of leaving it blank.
    if sta_list.count() == 0:
        _empty = QListWidgetItem(
            "No arrays loaded — load array data or set refsta in the "
            "applicable site rows.")
        _empty.setFlags(Qt.ItemFlag.NoItemFlags)
        sta_list.addItem(_empty)

    # Cascade group-header check to elements
    _cascade_guard = [False]

    def _on_item_changed(item):
        if _cascade_guard[0]:
            return
        if not item.data(Qt.ItemDataRole.UserRole + 2):
            return
        elem_items = item.data(Qt.ItemDataRole.UserRole)
        if not elem_items:
            return
        _cascade_guard[0] = True
        try:
            state_val = item.checkState()
            for ei in elem_items:
                if ei.flags() & Qt.ItemFlag.ItemIsEnabled:
                    ei.setCheckState(state_val)
        finally:
            _cascade_guard[0] = False

    sta_list.itemChanged.connect(_on_item_changed)

    def _set_all(state_val):
        _cascade_guard[0] = True
        try:
            for i in range(sta_list.count()):
                it = sta_list.item(i)
                if it.flags() & Qt.ItemFlag.ItemIsEnabled:
                    it.setCheckState(state_val)
        finally:
            _cascade_guard[0] = False

    sel_all_btn.clicked.connect(lambda: _set_all(Qt.CheckState.Checked))
    sel_none_btn.clicked.connect(lambda: _set_all(Qt.CheckState.Unchecked))
    outer.addWidget(sta_list)

    # ── BAZ plot ──────────────────────────────────────────────────────────────
    baz_pw = pg.PlotWidget(axisItems={'bottom': pg.DateAxisItem(orientation='bottom')})
    baz_pw.setBackground(theme.get('BG_CANVAS')); baz_pw.setMenuEnabled(False)
    baz_pw.setLabel('left', 'Back-azimuth', units='°',
                    color=theme.get('AXIS_TEXT'), size='9pt')
    baz_pw.hideAxis('top'); baz_pw.hideAxis('right')
    baz_pw.showGrid(x=True, y=True, alpha=0.15)
    baz_pw.setYRange(0, 360, padding=0)
    for _ax in ('left','bottom'):
        baz_pw.getAxis(_ax).setPen(pg.mkPen(theme.get('AXIS_PEN')))
        baz_pw.getAxis(_ax).setTextPen(pg.mkPen(theme.get('AXIS_TEXT')))
        baz_pw.getAxis(_ax).setStyle(tickFont=mono9)
    baz_pw.getAxis('bottom').utcOffset = 0
    _baz_scatter = pg.ScatterPlotItem(
        size=4, pen=None, brush=pg.mkBrush(theme.get('BAZ_SCATTER')))
    baz_pw.addItem(_baz_scatter)
    outer.addWidget(baz_pw, stretch=1)

    # ── Slowness plot ─────────────────────────────────────────────────────────
    slo_pw = pg.PlotWidget(axisItems={'bottom': pg.DateAxisItem(orientation='bottom')})
    slo_pw.setBackground(theme.get('BG_CANVAS')); slo_pw.setMenuEnabled(False)
    slo_pw.setLabel('left', 'Slowness', units='s/km',
                    color=theme.get('AXIS_TEXT'), size='9pt')
    # keep tick numbers in raw s/km — auto-SI would relabel as "ms/km",
    # which reads as milliseconds
    slo_pw.getAxis('left').enableAutoSIPrefix(False)
    slo_pw.hideAxis('top'); slo_pw.hideAxis('right')
    slo_pw.showGrid(x=True, y=True, alpha=0.15)
    for _ax in ('left','bottom'):
        slo_pw.getAxis(_ax).setPen(pg.mkPen(theme.get('AXIS_PEN')))
        slo_pw.getAxis(_ax).setTextPen(pg.mkPen(theme.get('AXIS_TEXT')))
        slo_pw.getAxis(_ax).setStyle(tickFont=mono9)
    slo_pw.getAxis('bottom').utcOffset = 0
    _slo_scatter = pg.ScatterPlotItem(
        size=4, pen=None, brush=pg.mkBrush(theme.get('SLOWNESS_SCATTER')))
    slo_pw.addItem(_slo_scatter)
    # Reference line at 340 m/s (infrasound) = 1/340 * 1000 ≈ 2.941 s/km
    _inf_ref = pg.InfiniteLine(pos=1000.0/340.0, angle=0,
                               pen=pg.mkPen(theme.get('SLOWNESS_REF_LINE'),
                                            width=1.0, style=Qt.PenStyle.DashLine))
    slo_pw.addItem(_inf_ref)
    outer.addWidget(slo_pw, stretch=1)

    # Link x-axes
    baz_pw.setXLink(slo_pw)

    # ── Crosshair cursors (linked by time) ────────────────────────────────────
    _ch_pen = pg.mkPen(theme.get('CURSOR_CROSSHAIR'), width=1,
                       style=Qt.PenStyle.DashLine)
    _ch_items = {}
    for _nm, _cpw in (("baz", baz_pw), ("slo", slo_pw)):
        _chv = pg.InfiniteLine(angle=90, movable=False, pen=_ch_pen)
        _chh = pg.InfiniteLine(angle=0,  movable=False, pen=_ch_pen)
        _chl = pg.TextItem('', color=theme.get('CURSOR_CROSSHAIR'),
                           anchor=(0.0, 1.0))
        _chl.setFont(QFont("Courier", 9))
        for _it in (_chv, _chh, _chl):
            _it.setZValue(22)
            _it.setVisible(False)
            _cpw.addItem(_it, ignoreBounds=True)
        _ch_items[_nm] = (_chv, _chh, _chl)

    def _hide_crosshairs():
        for _v, _h, _l in _ch_items.values():
            _v.setVisible(False); _h.setVisible(False); _l.setVisible(False)

    def _make_ch_handler(name, plot):
        other = "slo" if name == "baz" else "baz"
        def _on_move(evt):
            pos = evt[0]
            vb = plot.getViewBox()
            if not vb.sceneBoundingRect().contains(pos):
                _hide_crosshairs()
                return
            mp = vb.mapSceneToView(pos)
            x, y = mp.x(), mp.y()
            try:
                t_str = str(UTCDateTime(x))[11:19]
            except Exception:
                return
            txt = (f"{t_str}  {y:.1f}\u00b0" if name == "baz"
                   else f"{t_str}  {y:.2f} s/km")
            v, h, lab = _ch_items[name]
            v.setPos(x); h.setPos(y)
            lab.setText(txt); lab.setPos(x, y)
            v.setVisible(True); h.setVisible(True); lab.setVisible(True)
            # Other plot: time cursor follows along
            ov, oh, olab = _ch_items[other]
            ov.setPos(x); ov.setVisible(True)
            oh.setVisible(False); olab.setVisible(False)
        return _on_move

    dlg._ch_proxies = [
        pg.SignalProxy(baz_pw.scene().sigMouseMoved, rateLimit=30,
                       slot=_make_ch_handler("baz", baz_pw)),
        pg.SignalProxy(slo_pw.scene().sigMouseMoved, rateLimit=30,
                       slot=_make_ch_handler("slo", slo_pw)),
    ]

    # ── Status / close ────────────────────────────────────────────────────────
    res_lbl = QLabel("Select stations and parameters, then click Compute Trend.")
    res_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; padding:2px 0px;")
    res_lbl.setWordWrap(True)
    outer.addWidget(res_lbl)

    bot_w = QWidget(); bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w); bot_l.setContentsMargins(0,2,0,0); bot_l.addStretch()
    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # Register time-field updater for dual cursor sync
    _updater = (t0_entry, t1_entry)
    _st._fk_time_updaters.append(_updater)
    def _on_dlg_close():
        if _updater in _st._fk_time_updaters:
            _st._fk_time_updaters.remove(_updater)
    dlg.finished.connect(lambda _: _on_dlg_close())

    # ── Compute callback ──────────────────────────────────────────────────────
    def _compute():
        from obspy.signal.array_analysis import array_processing

        _traces = []
        for i in range(sta_list.count()):
            it = sta_list.item(i)
            if it.data(Qt.ItemDataRole.UserRole + 2):   # skip group headers
                continue
            if it.checkState() == Qt.CheckState.Checked:
                tr = it.data(Qt.ItemDataRole.UserRole)
                if tr is not None:
                    _traces.append(tr)
        if len(_traces) < 2:
            res_lbl.setText("Check at least 2 stations with coordinates.")
            return
        try:
            t0_ep  = float(UTCDateTime(t0_entry.text().strip()))
            t1_ep  = float(UTCDateTime(t1_entry.text().strip()))
            fmin_v = float(fmin_e.text())
            fmax_v = float(fmax_e.text())
            win_v  = float(win_e.text())
            ovlp_v = float(ovlp_e.text())
            smax_v = float(smax_e.text())
            ds_v   = float(ds_e.text())
        except Exception as exc:
            res_lbl.setText(f"Parameter error: {exc}")
            return
        if t1_ep <= t0_ep or fmax_v <= fmin_v or win_v <= 0 or not (0 < ovlp_v < 1):
            res_lbl.setText("Check parameter values (end>start, fmax>fmin, 0<overlap<1).")
            return

        compute_btn.setEnabled(False)
        res_lbl.setText(f"Computing FK Trend for {len(_traces)} stations…")
        _id = dlg_id

        def _worker():
            s = _sigs_ref()
            try:
                from obspy import Stream as _Stream
                st = _Stream()
                # Deduplicate by station: keep only the trace whose time
                # range best overlaps the requested window.  ObsPy's
                # array_processing requires all traces to cover stime.
                _best_per_sta = {}
                for tr in _traces:
                    sta = tr.stats.station
                    t0_tr = float(tr.stats.starttime)
                    t1_tr = float(tr.stats.endtime)
                    overlap = max(0, min(t1_tr, t1_ep) - max(t0_tr, t0_ep))
                    prev = _best_per_sta.get(sta)
                    if prev is None or overlap > prev[1]:
                        _best_per_sta[sta] = (tr, overlap)
                _deduped = [v[0] for v in _best_per_sta.values() if v[1] > 0]

                for tr in _deduped:
                    tc = tr.copy()
                    tc.trim(UTCDateTime(t0_ep), UTCDateTime(t1_ep))
                    try:
                        stla = float(tr.stats.sac["stla"])
                        stlo = float(tr.stats.sac["stlo"])
                        stel = float(tr.stats.sac.get("stel", 0.0))
                        tc.stats.coordinates = {
                            'latitude':  stla,
                            'longitude': stlo,
                            'elevation': stel,
                        }
                    except (AttributeError, KeyError, TypeError):
                        continue   # skip traces with no coordinates
                    st += tc

                if len(st) < 2:
                    raise ValueError("fewer than 2 stations with valid coordinates")

                # Use actual stream bounds — trim can shift starttime by
                # a fraction of a sample, and ObsPy's array_processing
                # rejects stime < earliest trace starttime.
                stime = max(tr.stats.starttime for tr in st)
                etime = min(tr.stats.endtime   for tr in st)
                sll   = -smax_v
                result = array_processing(
                    st,
                    win_len    = win_v,
                    win_frac   = ovlp_v,
                    sll_x      = sll,  slm_x = smax_v,
                    sll_y      = sll,  slm_y = smax_v,
                    sl_s       = ds_v,
                    semb_thres = -1e9, vel_thres = -1e9,
                    frqlow     = fmin_v,
                    frqhigh    = fmax_v,
                    stime      = stime,
                    etime      = etime,
                    prewhiten  = 0,
                    coordsys   = 'lonlat',
                    timestamp  = 'julsec',
                    method     = 0,   # Bartlett beamforming
                )
                # result columns: time, rel_power, abs_power, baz, slowness
                # array_processing returns baz in [-180, 180); wrap to [0, 360)
                if s: s.psd_done.emit({
                    "dlg_id":  _id,
                    "times":   result[:, 0],
                    "baz":     result[:, 3] % 360.0,
                    "slow":    result[:, 4],
                    "n_sta":   len(_traces),
                    "win_v":   win_v,
                    "fmin":    fmin_v,
                    "fmax":    fmax_v,
                })
            except Exception as exc:
                if s: s.psd_done.emit({"dlg_id": _id, "error": str(exc)})

        threading.Thread(target=_worker, daemon=True).start()

    def _on_trend_done(payload):
        if payload.get("dlg_id") != dlg_id:
            return
        compute_btn.setEnabled(True)
        if "error" in payload:
            res_lbl.setText(f"Error: {payload['error']}")
            return
        times = payload["times"]
        baz   = payload["baz"]
        slow  = payload["slow"]
        _baz_scatter.setData(x=times, y=baz)
        _slo_scatter.setData(x=times, y=slow)
        slo_pw.setYRange(0, float(slow.max()) * 1.1 + 0.1, padding=0)
        res_lbl.setText(
            f"{payload['n_sta']} sta · {len(times)} windows · "
            f"{payload['win_v']:.0f} s win · "
            f"{payload['fmin']:.3g}–{payload['fmax']:.3g} Hz"
        )

    s = _sigs_ref()
    if s: connect_until_closed(dlg, s.psd_done, _on_trend_done)
    compute_btn.clicked.connect(_compute)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
