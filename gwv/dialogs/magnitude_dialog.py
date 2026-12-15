# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/magnitude_dialog.py — network magnitude (mb) dialog.

Workflow:
  1. Pick an origin (defaults to the preferred origin; auto if only one).
  2. Amplitudes are strictly assoc-gated: only amplitude rows whose arid
     appears in the assoc table for the chosen orid are listed.
  3. Each row gets a station mb = log10(A/T) + unit_offset + Q(Δ,h) for
     the selected correction method (JSON files in gwv/data/magnitudes/,
     default Veith–Clawson); rows that cannot be computed show the reason
     and cannot be included.
  4. Include/exclude checkboxes drive the live network mb (MLE / mean /
     median / std / n) and the mb-vs-distance plot: median line, 95%
     confidence interval on the network mean (dot-dashed purple,
     ±t(0.975, n−1)·std/sqrt(n) over the included stations) and a shaded
     95% prediction band for individual stations
     (±t·std·sqrt(1 + 1/n)) computed from the DEFAULT-included rows
     (gates only — manual unchecks don't shrink it, so an excluded
     outlier can't hide the evidence).  Included points outside the
     prediction band plot red.  Both use Student-t quantiles and are
     suppressed below n = 5 (_MIN_STAT_N) where the std estimate is too
     unstable to support an interval claim.
  5. Accept writes netmag + stamag rows (magdef 'd'/'n' per checkbox) via
     db.save_network_mb, superseding any prior GWV solution for the same
     origin/magtype, and updates origin.mb/mbid.
"""

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QAbstractItemView, QHeaderView, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont, QColor
from PySide6.QtCore import Qt
import numpy as np
import pyqtgraph as pg
from scipy.stats import t as t_dist
from obspy import UTCDateTime
from obspy.geodetics import locations2degrees

from .. import state as _st
from .. import theme
from ..signals import _sigs_ref, connect_until_closed
from ..analysis.magnitudes import (station_mb, network_mb, load_methods,
                                   method_correction,
                                   DEFAULT_METHOD, MagMethodError)

_COLUMNS = ["Use", "Sta", "Phase", "Arid", "Ampid", "Amp (nm)",
            "Per (s)", "Δ (°)", "Q(Δ,h)", "mb", "Res"]

# Minimum station count before the CI lines / prediction band are drawn.
# Below this the sample std is too unstable for any interval claim.
_MIN_STAT_N = 5


def _make_item(text, align=Qt.AlignmentFlag.AlignRight
                          | Qt.AlignmentFlag.AlignVCenter):
    it = QTableWidgetItem(str(text))
    it.setTextAlignment(align)
    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return it


def magnitude_dialog():
    """Open the non-modal network magnitude dialog."""
    from ..plot.canvas import set_status
    db = _st._db[0]
    if db is None:
        set_status("Open or create a project database first.")
        return
    origins = db.get_origins()
    if not origins:
        set_status("No origins in database — locate or import an origin first.")
        return
    pref = db.get_preferred_origin()
    pref_orid = pref["orid"] if pref else origins[-1]["orid"]

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Magnitude (mb)")
    from ..plot.export import install_capture
    install_capture(dlg, "magnitude")
    dlg.resize(1420, 720)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(6)

    mono9 = QFont("Arial", 12)

    def _lbl(txt):
        l = QLabel(txt); l.setFont(mono9)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    _combo_ss = (
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")

    # ── Top row: origin + amptype selectors ───────────────────────────────────
    top_w = QWidget(); top_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    top_l = QHBoxLayout(top_w); top_l.setContentsMargins(0, 0, 0, 0)
    top_l.setSpacing(6)

    top_l.addWidget(_lbl("Origin:"))
    orig_combo = QComboBox(); orig_combo.setFont(mono9)
    orig_combo.setToolTip(
        "Origin whose associated amplitudes are magnituded.\n"
        "Distances and Q(\u0394) corrections are computed from this origin.")
    orig_combo.setStyleSheet(_combo_ss)
    for o in origins:
        tag = "  [preferred]" if o["orid"] == pref_orid else ""
        orig_combo.addItem(
            f"orid {o['orid']} · {str(UTCDateTime(o['time']))[:19]} · "
            f"{o['lat']:.3f},{o['lon']:.3f} · h={o['depth']:.0f} km{tag}",
            o["orid"])
        if o["orid"] == pref_orid:
            orig_combo.setCurrentIndex(orig_combo.count() - 1)
    top_l.addWidget(orig_combo)

    # Correction method: one entry per JSON file in gwv/data/magnitudes/.
    try:
        _methods = load_methods()
    except MagMethodError as _e:
        set_status(str(_e).split('\n')[0])
        return

    top_l.addWidget(_lbl("Method:"))
    meth_combo = QComboBox(); meth_combo.setFont(mono9)
    meth_combo.setToolTip(
        "Attenuation / correction method from the JSON magnitude registry\n"
        "(gwv/data/magnitudes).  Selecting a method auto-selects the\n"
        "amplitude type it consumes and resets the distance gate to the\n"
        "method's valid \u0394 range.")
    meth_combo.setStyleSheet(_combo_ss)
    for _k in sorted(_methods, key=lambda k: _methods[k]["name"]):
        meth_combo.addItem(_methods[_k]["name"], _k)
        meth_combo.setItemData(meth_combo.count() - 1,
                               _methods[_k].get("citation", ""),
                               Qt.ItemDataRole.ToolTipRole)
        if _k == DEFAULT_METHOD:
            meth_combo.setCurrentIndex(meth_combo.count() - 1)
    top_l.addWidget(meth_combo)

    def _method():
        return _methods[meth_combo.currentData()]

    top_l.addWidget(_lbl("Amp type:"))
    atype_lbl = QLabel(); atype_lbl.setFont(mono9)
    atype_lbl.setToolTip(
        "Amplitude type (amplitude.amptype) the selected method consumes —\n"
        "fixed by the method's definition.  Shows how many measured rows of\n"
        "that type the selected origin has.")
    atype_lbl.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; padding:2px 8px;")
    top_l.addWidget(atype_lbl)

    def _atype():
        return _method().get("amptype", "A5/2")

    def _refresh_atype_lbl():
        want = _atype()
        n = sum(1 for a in _all_amps
                if (a.get("amptype") or "-").strip() == want)
        atype_lbl.setText(f"{want}  ({n} measured)" if n
                          else f"{want}  (none measured)")

    _spin_ss = (
        f"QDoubleSpinBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 4px; }}")

    def _dspin():
        sb = QDoubleSpinBox(); sb.setFont(mono9)
        sb.setStyleSheet(_spin_ss)
        sb.setDecimals(1)
        sb.setSingleStep(1.0)
        sb.setSuffix("°")
        sb.setKeyboardTracking(False)
        return sb

    top_l.addWidget(_lbl("Δ min:"))
    dmin_spin = _dspin()
    dmin_spin.setToolTip(
        "Distance gate: stations closer than this are excluded from the\n"
        "network solution (shown as \u00d7 in the plot).  Default is the\n"
        "method's teleseismic convention (e.g. 20\u00b0 for mb).")
    top_l.addWidget(dmin_spin)
    top_l.addWidget(_lbl("Δ max:"))
    dmax_spin = _dspin()
    dmax_spin.setToolTip(
        "Distance gate: stations beyond this are excluded from the network\n"
        "solution.  Limited to the method's tabulated \u0394 range; beyond\n"
        "~75\u00b0 tabulated corrections may extrapolate (Pdiff).")
    top_l.addWidget(dmax_spin)

    def _apply_method_gate():
        """
        Distance gate: stations outside [Δ min, Δ max] are excluded from
        the network solution (shown as × in the plot).  Spinner limits
        come from the selected method's table so the gate can never
        operate beyond its Δ range.  Default Δ min is the method's
        default_delta_min (e.g. 20° — the teleseismic mb convention;
        VC's short-distance branch and GR's Δ<20° values are not
        reliable for mb); default Δ max includes everything.
        """
        m = _method()
        d_lo = float(m["_deltas"][0]); d_hi = float(m["_deltas"][-1])
        d_min_def = min(max(float(m.get("default_delta_min", d_lo)),
                            d_lo), d_hi)
        for sb, val in ((dmin_spin, d_min_def), (dmax_spin, d_hi)):
            sb.blockSignals(True)
            sb.setRange(d_lo, d_hi)
            sb.setValue(val)
            sb.blockSignals(False)

    _apply_method_gate()

    # Measurement band: when changed from the IDC default, every listed
    # A5/2 amplitude is re-measured live over its saved window (amplitude
    # time/duration) with the new zero-phase bandpass.  Re-measured values
    # are temporary — the stored amplitude rows are not modified.
    # A5/2-only by design: methods with a band fixed by their definition
    # (e.g. GR mB is broadband — Vmax/2π, IASPEI 0.2–30 s) would break
    # under a user band, so the controls are disabled for them
    # (_apply_method_gate).
    from .amplitude_dialog import (_remove_response as _amp_rr,
                                   _a5_2_measure, _METHOD_POSTFILTER,
                                   _METHOD_PREFILT)
    _BAND_DEF = tuple(_METHOD_POSTFILTER['A5_2'])

    def _fspin(val, lo, hi):
        sb = QDoubleSpinBox(); sb.setFont(mono9)
        sb.setStyleSheet(_spin_ss)
        sb.setRange(lo, hi); sb.setDecimals(2)
        sb.setSingleStep(0.05); sb.setValue(val)
        sb.setSuffix(" Hz")
        sb.setKeyboardTracking(False)
        return sb

    top_l.addWidget(_lbl("Band:"))
    _band_tip = (
        "Measurement bandpass for A5/2 amplitudes.  Set the band, then\n"
        "press Apply: every listed amplitude is re-measured over its saved\n"
        "window with the new zero-phase band.  Re-measured values are\n"
        "temporary — stored amplitude rows are untouched until Update Amps.")
    flo_spin = _fspin(_BAND_DEF[0], _METHOD_PREFILT['A5_2'][0], 10.0)
    flo_spin.setToolTip(_band_tip)
    top_l.addWidget(flo_spin)
    top_l.addWidget(_lbl("–"))
    fhi_spin = _fspin(_BAND_DEF[1], 0.5, 20.0)
    fhi_spin.setToolTip(_band_tip)
    top_l.addWidget(fhi_spin)
    # Re-measurement only runs on Apply — spinning the band does nothing
    # until then, so large datasets aren't re-deconvolved per click.
    apply_btn = QPushButton("Apply")
    apply_btn.setFont(mono9)
    apply_btn.setStyleSheet(
        f"QPushButton {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; "
        f"padding:2px 10px; }}")
    apply_btn.setToolTip(
        "Re-measure all listed amplitudes with the band at left and\n"
        "refresh the table and both plots.  Nothing recomputes until\n"
        "pressed.")
    top_l.addWidget(apply_btn)
    top_l.addStretch()
    outer.addWidget(top_w)

    _band_na_tip = (
        "Measurement band is fixed by this method's definition —\n"
        "e.g. GR mB is broadband (Vmax/2\u03c0, IASPEI 0.2\u201330 s).\n"
        "Band re-measurement applies to A5/2 methods only.")

    def _apply_band_gate():
        """Enable the band controls only for A5/2-consuming methods."""
        ok = _method().get("amptype", "A5/2") == "A5/2"
        for w in (flo_spin, fhi_spin):
            w.setEnabled(ok)
            w.setToolTip(_band_tip if ok else _band_na_tip)
        apply_btn.setEnabled(ok)
        apply_btn.setToolTip(
            ("Re-measure all listed amplitudes with the band at left and\n"
             "refresh the table and both plots.  Nothing recomputes until\n"
             "pressed.") if ok else _band_na_tip)

    _apply_band_gate()

    # ── Table ─────────────────────────────────────────────────────────────────
    _fg = theme.get('FG_TEXT'); _fg_dim = theme.get('FG_DIM')
    _border = theme.get('BORDER')
    tbl = QTableWidget(0, len(_COLUMNS))
    tbl.setHorizontalHeaderLabels(_COLUMNS)
    tbl.setFont(mono9)
    tbl.verticalHeader().setVisible(False)
    tbl.setAlternatingRowColors(True)
    tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    tbl.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.Stretch)
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_TABLE')}; "
        f"alternate-background-color:{theme.get('BG_ALT_ROW')}; "
        f"color:{_fg}; gridline-color:{_border}; border:none; "
        f"selection-background-color:{theme.get('ACCENT')}; "
        f"selection-color:{_fg}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"color:{_fg_dim}; border:none; border-right:1px solid {_border}; "
        f"border-bottom:1px solid {_border}; padding:3px 5px; }}")
    tbl.setMinimumHeight(180)
    outer.addWidget(tbl, stretch=2)

    # ── Network mb panel ──────────────────────────────────────────────────────
    net_lbl = QLabel("Network mb: —")
    net_lbl.setFont(QFont("Arial", 13, QFont.Weight.Bold))
    net_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')};")

    # ── Plot: mb vs distance ──────────────────────────────────────────────────
    plot = pg.PlotWidget()
    plot.setBackground(theme.get('BG_CANVAS')); plot.setMenuEnabled(False)
    plot.setLabel('bottom', 'Distance (°)',
                  color=theme.get('AXIS_TEXT'), size='9pt')
    plot.setLabel('left', 'station mb',
                  color=theme.get('AXIS_TEXT'), size='9pt')
    plot.showGrid(x=True, y=True, alpha=0.25)

    # ── Attenuation QC plot (left half; slaved to the Method combo) ──────────
    ainfo = _lbl("")
    # Percentile-band legend, same style as the PSD CDF legend: gray
    # chip, each range in its band's fill color, top right.
    aleg = QLabel(
        "<span style='background-color:#dbdbdb;'>"
        "<b>&nbsp;<span style='color:#99c7ec;'>5\u201395%</span>"
        "&nbsp;<span style='color:#fffad2;'>20\u201380%</span>"
        "&nbsp;<span style='color:#f5a275;'>40\u201360%</span>&nbsp;</b>"
        "</span>"
        "&nbsp;<b><span style='color:#555555;'>"
        "\u2212\u00b7\u2212 95% pred</span></b>")
    aleg.setFont(QFont("Arial", 12))
    aleg.setToolTip(
        "Shaded: empirical percentile bands of the station residuals\n"
        "(station mb \u2212 mb_net), SAC2PSD colors — descriptive only.\n"
        "Dot-dashed: 95% prediction interval (t-based, same rule as\n"
        "the magnitude plot's gray band) — points outside it plot red.")
    aleg.setVisible(False)
    aplot = pg.PlotWidget()
    aplot.setBackground(theme.get('BG_CANVAS'))
    aplot.setMenuEnabled(False)
    aplot.setLabel('bottom', 'Distance (°)',
                   color=theme.get('AXIS_TEXT'), size='9pt')
    aplot.showGrid(x=True, y=True, alpha=0.25)
    aplot.setToolTip(
        "Attenuation QC: measured log-amplitude term vs distance against\n"
        "the expected curve mb_net \u2212 Q(\u0394,h) for the selected "
        "method's\namplitude type (default gates only — manual unchecks in "
        "the table\ndo not move the curve or bands).")

    # Split row: Attenuation QC (left) | station mb vs Δ (right)
    split_l = QHBoxLayout(); split_l.setSpacing(8)
    left_l = QVBoxLayout(); left_l.setSpacing(2)
    arow_l = QHBoxLayout(); arow_l.setContentsMargins(0, 0, 0, 0)
    arow_l.addWidget(ainfo); arow_l.addStretch(); arow_l.addWidget(aleg)
    left_l.addLayout(arow_l)
    left_l.addWidget(aplot, stretch=1)
    right_l = QVBoxLayout(); right_l.setSpacing(2)
    right_l.addWidget(net_lbl)
    right_l.addWidget(plot, stretch=1)
    split_l.addLayout(left_l, 1)
    split_l.addLayout(right_l, 1)
    outer.addLayout(split_l, stretch=3)

    _accent = theme.get('ACCENT')
    scat_in = pg.ScatterPlotItem(size=9, brush=pg.mkBrush(_accent),
                                 pen=pg.mkPen('#000000'))
    scat_out = pg.ScatterPlotItem(size=9, symbol='x',
                                  pen=pg.mkPen('#888888', width=2),
                                  brush=None)
    # Prediction band: mean ± 1.96·std of the DEFAULT-included stations
    # (Δ/phase gates only — manual unchecks are ignored so an outlier
    # cannot hide itself by being excluded).  Points outside it plot red.
    band = pg.LinearRegionItem(orientation='horizontal', movable=False,
                               brush=pg.mkBrush(128, 128, 128, 45),
                               pen=pg.mkPen(None))
    band.setZValue(-10)
    med_line = pg.InfiniteLine(angle=0, movable=False,
                               pen=pg.mkPen(_accent, width=1,
                                            style=Qt.PenStyle.DashLine))
    # 95% confidence interval on the network mean: mean ± 1.96·std/√n,
    # dot-dashed dark slate-purple, labeled on the upper line, far right.
    _CI_COLOR = '#6a5acd'
    _ci_pen = pg.mkPen(_CI_COLOR, width=1, style=Qt.PenStyle.DashDotLine)
    ci_lo_line = pg.InfiniteLine(angle=0, movable=False, pen=_ci_pen)
    ci_hi_line = pg.InfiniteLine(angle=0, movable=False, pen=_ci_pen)
    # CI label hangs BELOW its line; the band label sits ABOVE the band
    # top edge, which is always higher than the CI top — no collision.
    ci_label = pg.TextItem("95% CI", color=_CI_COLOR, anchor=(1.0, -0.1))
    ci_label.setFont(QFont("Arial", 9))
    band_label = pg.TextItem("95% prediction band", color='#000000',
                             anchor=(1.0, 1.1))
    band_label.setFont(QFont("Arial", 9))
    plot.addItem(band); plot.addItem(med_line); plot.addItem(band_label)
    plot.addItem(ci_lo_line); plot.addItem(ci_hi_line); plot.addItem(ci_label)
    plot.addItem(scat_in); plot.addItem(scat_out)
    sta_labels = []

    # ── Bottom row: status + Accept ───────────────────────────────────────────
    bot_w = QWidget(); bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w); bot_l.setContentsMargins(0, 0, 0, 0)
    stat_lbl = _lbl("")
    bot_l.addWidget(stat_lbl); bot_l.addStretch()
    upd_btn = QPushButton("Update Amps")
    upd_btn.setFont(QFont("Arial", 12))
    upd_btn.setStyleSheet(
        f"QPushButton {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; "
        f"padding:4px 14px; }}"
        f"QPushButton:disabled {{ color:{theme.get('FG_DIM')}; }}")
    upd_btn.setEnabled(False)
    upd_btn.setToolTip(
        "Overwrite the stored amplitude rows with the re-measured "
        "(custom band) values.  Update-in-place per ampid — rows that "
        "could not be re-measured are left untouched.")
    bot_l.addWidget(upd_btn)
    # User decides which method's solution lands in origin.mb/mbid.
    # Default follows the method's JSON origin_mb flag (VC: the
    # IDC-convention mb) and resets on method change.
    orig_mb_chk = QCheckBox("Set origin.mb")
    orig_mb_chk.setFont(mono9)
    orig_mb_chk.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    orig_mb_chk.setToolTip(
        "On Accept, also write the network magnitude into the origin "
        "row's mb/mbid fields.")
    bot_l.addWidget(orig_mb_chk)
    accept_btn = QPushButton("Accept")
    accept_btn.setToolTip(
        "Write the network magnitude (netmag row) and per-station stamag\n"
        "rows to the database.  Include/exclude checkboxes set each\n"
        "station's magdef flag ('d' defining / 'n' non-defining).")
    accept_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    accept_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for('ACCENT')}; border:none; padding:4px 18px;")
    bot_l.addWidget(accept_btn)
    outer.addWidget(bot_w)

    # ── Data / state ──────────────────────────────────────────────────────────
    _rows = []            # list of row dicts for current origin+amptype
    _all_amps = []        # assoc-gated amplitude rows for current origin
    _assoc_by_arid = {}
    _origin = [None]
    _loading = [False]    # guard against cellChanged storms during rebuild
    _excluded = set()     # ampids unchecked by the user (survives live reloads)
    _phase_incl = set()   # ampids the user checked DESPITE the phase gate
    _bb_cache = {}        # ampid → (t_arr, disp_m, sr) broadband, or error str
    _remeas_cache = {}    # (ampid, band) → measurement dict

    def _band():
        return (round(flo_spin.value(), 3), round(fhi_spin.value(), 3))

    def _band_custom():
        # The band only applies to A5/2 methods (controls are disabled
        # otherwise) — other methods always use stored values.
        if _method().get("amptype", "A5/2") != "A5/2":
            return False
        b = _band()
        return (abs(b[0] - _BAND_DEF[0]) > 1e-6
                or abs(b[1] - _BAND_DEF[1]) > 1e-6)

    def _find_trace(sta, chan, t0, t1):
        """Loaded trace matching sta (+chan when stored) covering [t0,t1]."""
        from ..picks import trace_matches_chan
        for tr in (_st.state.get('unique_traces') or []):
            s = tr.stats
            if s.station != sta:
                continue
            if chan and chan != '-' and not trace_matches_chan(tr, chan):
                continue
            if (s.starttime.timestamp <= t0
                    and s.endtime.timestamp >= t1):
                return tr
        return None

    def _remeasure(amp, sta, band):
        """
        Re-measure a stored A5/2 amplitude over its saved window with
        *band*.  Response removal (broadband DISP) is cached per ampid so
        spinning the band only re-runs the cheap bandpass + swing pick.
        Returns the measurement dict ({'amp','per',...} or {'error':...}).
        """
        key = (amp['ampid'], band)
        if key in _remeas_cache:
            return _remeas_cache[key]
        t0  = amp.get('time') or -1.0
        dur = amp.get('duration') or -1.0
        if t0 <= 0 or dur <= 0:
            out = {'error': 'no saved window'}
        else:
            bb = _bb_cache.get(amp['ampid'])
            if bb is None:
                tr  = _find_trace(sta, (amp.get('chan') or '').strip(),
                                  t0, t0 + dur)
                inv = _st._inventory[0]
                if tr is None:
                    bb = 'trace not loaded'
                elif inv is None:
                    bb = 'no inventory'
                else:
                    try:
                        bb = _amp_rr(tr, inv, 'A5_2', postfilt=None)
                    except Exception as e:
                        bb = f'{e}'
                _bb_cache[amp['ampid']] = bb
            if isinstance(bb, str):
                out = {'error': bb}
            else:
                t_arr, data, sr = bb
                out = _a5_2_measure(t_arr, data, sr, t0, t0 + dur, band)
        _remeas_cache[key] = out
        return out

    def _current_orid():
        return orig_combo.currentData()

    def _delta_for(assoc, o):
        """Assoc delta (deg) when set, else compute from site coords."""
        d = assoc.get("delta")
        if d is not None and d > 0:
            return float(d)
        site = db.get_site(assoc["sta"], epoch=o["time"])
        if site is None or site.get("lat") is None:
            return None
        return float(locations2degrees(o["lat"], o["lon"],
                                       site["lat"], site["lon"]))

    def _load_origin():
        """Gather assoc-gated amplitudes for the selected origin."""
        _all_amps.clear(); _assoc_by_arid.clear()
        o = db.get_origin(_current_orid())
        _origin[0] = o
        if o is None:
            return
        for a in db.get_assocs_for_orid(o["orid"]):
            _assoc_by_arid[a["arid"]] = a
        for amp in db.get_all_amplitude():
            if amp.get("arid") in _assoc_by_arid:
                _all_amps.append(amp)
        _refresh_atype_lbl()

    def _build_rows():
        """Compute per-station mb rows for the current amptype."""
        _rows.clear()
        o = _origin[0]
        if o is None:
            return
        atype = _atype()
        depth = float(o.get("depth") or 0.0)
        band = _band()
        custom = _band_custom()
        from ..dsp import _is_infrasound_channel
        from fnmatch import fnmatchcase as _fnmc

        # ── Phase gate (method JSON 'phases' / 'fallback_phases') ─────────
        # Rows whose phase the method is not calibrated for are computed
        # but unchecked by default; the analyst can re-check them.
        # fallback_phases (e.g. Pn for P) count only when the station has
        # no primary-phase row — near the crossover distance P and Pn are
        # often indistinguishable, so a Pn-only station stands in for P
        # (the Δ gate still applies).
        m_phases = _method().get("phases")
        m_fallback = _method().get("fallback_phases") or []

        def _phase_match(ph, pats):
            return any(_fnmc(ph, p) for p in pats)

        primary_stas = set()
        if m_phases:
            for amp in _all_amps:
                if (amp.get("amptype") or "-").strip() != atype:
                    continue
                a = _assoc_by_arid[amp["arid"]]
                if _phase_match((a.get("phase") or "").strip(), m_phases):
                    primary_stas.add(a["sta"])

        for amp in _all_amps:
            if (amp.get("amptype") or "-").strip() != atype:
                continue
            assoc = _assoc_by_arid[amp["arid"]]
            # mb is a P-wave magnitude: skip infrasound channels/phases
            if (_is_infrasound_channel(amp.get("chan"))
                    or (assoc.get("phase") or "").upper().startswith("I")):
                continue
            _ph = (assoc.get("phase") or "").strip()
            if m_phases is None:
                phase_ok = True
            elif _phase_match(_ph, m_phases):
                phase_ok = True
            elif _phase_match(_ph, m_fallback):
                phase_ok = assoc["sta"] not in primary_stas
            else:
                phase_ok = False
            row = dict(ampid=amp["ampid"], arid=amp["arid"],
                       sta=assoc["sta"], phase=assoc.get("phase") or "-",
                       amp=amp.get("amp"), per=amp.get("per"),
                       delta=None, P=None, mb=None, reason=None,
                       include=False, gated=False, remeas=False,
                       pgated=not phase_ok)
            # Non-default band: re-measure from the waveform over the saved
            # window.  Stored (0.8-4.5 Hz) values are never mixed into a
            # custom-band solution — rows that cannot be re-measured show
            # the reason and are excluded.
            if custom and atype == "A5/2":
                res = _remeasure(amp, assoc["sta"], band)
                if res.get("error"):
                    row["reason"] = f"re-meas: {res['error']}"
                    _rows.append(row)
                    continue
                row["amp"], row["per"] = res["amp"], res["per"]
                row["remeas"] = True
            units = (amp.get("units") or "").strip().lower()
            want_units = (_method().get("input_units") or "nm").lower()
            if units and units != want_units:
                row["reason"] = f"units '{units}' ≠ {want_units}"
            else:
                row["delta"] = _delta_for(assoc, o)
                if row["delta"] is None:
                    row["reason"] = "no Δ (assoc/site)"
                else:
                    mb, P = station_mb(row["amp"], row["per"],
                                       row["delta"], depth,
                                       method=_method())
                    if mb is None:
                        row["reason"] = P     # reason string
                    else:
                        row["mb"], row["P"] = mb, P
                        row["gated"] = not (dmin_spin.value()
                                            <= row["delta"]
                                            <= dmax_spin.value())
                        row["include"] = (
                            not row["gated"]
                            and (not row["pgated"]
                                 or amp["ampid"] in _phase_incl)
                            and amp["ampid"] not in _excluded)
            _rows.append(row)
        _rows.sort(key=lambda r: (r["delta"] is None,
                                  r["delta"] or 0.0, r["sta"]))

    def _stats():
        return network_mb([r["mb"] for r in _rows if r["include"]])

    def _refresh_table():
        _loading[0] = True
        tbl.setRowCount(len(_rows))
        st = _stats()
        for i, r in enumerate(_rows):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable
                         | Qt.ItemFlag.ItemIsEnabled)
            if r["mb"] is None or r["gated"]:
                chk.setFlags(Qt.ItemFlag.ItemIsEnabled)  # not checkable
                chk.setCheckState(Qt.CheckState.Unchecked)
            else:
                chk.setCheckState(Qt.CheckState.Checked if r["include"]
                                  else Qt.CheckState.Unchecked)
                if r.get("pgated"):
                    chk.setToolTip(
                        f"Phase {r['phase']} is outside this method's "
                        f"calibration ({', '.join(_method().get('phases') or [])})"
                        f" — unchecked by default; check to include anyway.")
            tbl.setItem(i, 0, chk)
            tbl.setItem(i, 1, _make_item(r["sta"],
                        Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter))
            _ph_it = _make_item(r["phase"],
                                Qt.AlignmentFlag.AlignLeft
                                | Qt.AlignmentFlag.AlignVCenter)
            if r.get("pgated"):
                _ph_it.setForeground(QColor('#b08030'))
                _ph_it.setToolTip("phase-gated (see Use checkbox)")
            tbl.setItem(i, 2, _ph_it)
            tbl.setItem(i, 3, _make_item(r["arid"]))
            tbl.setItem(i, 4, _make_item(r["ampid"]))
            tbl.setItem(i, 5, _make_item(
                f"{r['amp']:.1f}{'*' if r.get('remeas') else ''}"
                if r["amp"] is not None else "-"))
            tbl.setItem(i, 6, _make_item(
                f"{r['per']:.2f}" if r["per"] is not None else "-"))
            tbl.setItem(i, 7, _make_item(
                f"{r['delta']:.2f}" if r["delta"] is not None else "-"))
            if r["mb"] is None:
                it = _make_item(r["reason"] or "-",
                                Qt.AlignmentFlag.AlignLeft
                                | Qt.AlignmentFlag.AlignVCenter)
                it.setForeground(QColor('#c06060'))
                tbl.setItem(i, 8, _make_item("-"))
                tbl.setItem(i, 9, it)
                tbl.setItem(i, 10, _make_item("-"))
            else:
                tbl.setItem(i, 8, _make_item(f"{r['P']:.2f}"))
                tbl.setItem(i, 9, _make_item(f"{r['mb']:.2f}"))
                res = (r["mb"] - st["mean"]) if st["mean"] is not None else None
                tbl.setItem(i, 10, _make_item(
                    f"{res:+.2f}" if res is not None else "-"))
        _loading[0] = False

    def _refresh_residuals():
        st = _stats()
        for i, r in enumerate(_rows):
            if r["mb"] is None:
                continue
            res = (r["mb"] - st["mean"]) if st["mean"] is not None else None
            tbl.item(i, 10).setText(
                f"{res:+.2f}" if res is not None else "-")

    def _refresh_net():
        st = _stats()
        upd_btn.setEnabled(_band_custom()
                           and any(r.get("remeas") for r in _rows))
        _b = (f"   [band {_band()[0]:g}-{_band()[1]:g} Hz*]"
              if _band_custom() else "")
        if st["n"] == 0:
            net_lbl.setText(f"Network mb: —  (no included stations){_b}")
        else:
            net_lbl.setText(
                f"Network mb (MLE): {st['mle']:.2f}   "
                f"mean: {st['mean']:.2f}   median: {st['median']:.2f}   "
                f"std: {st['std']:.2f}   n: {st['n']}{_b}")

    def _refresh_plot():
        for tl in sta_labels:
            plot.removeItem(tl)
        sta_labels.clear()
        inc = [(r["delta"], r["mb"], r["sta"]) for r in _rows
               if r["include"] and r["mb"] is not None]
        exc = [(r["delta"], r["mb"], r["sta"]) for r in _rows
               if not r["include"] and r["mb"] is not None]

        # Prediction band from default-included rows (gates only, not
        # manual unchecks) — mean ± t(0.975, n−1)·std·sqrt(1 + 1/n) for
        # individual stations.  Student-t (not 1.96) so the band widens
        # honestly at small n; below _MIN_STAT_N the std estimate is too
        # unstable to claim any interval, so nothing is drawn.
        def_vals = [r["mb"] for r in _rows
                    if r["mb"] is not None and not r["gated"]
                    and not r.get("pgated")]
        pred = None
        n_d = len(def_vals)
        if n_d >= _MIN_STAT_N:
            pm = float(np.mean(def_vals))
            ps = float(np.std(def_vals, ddof=1))
            tcrit = float(t_dist.ppf(0.975, n_d - 1))
            half = tcrit * ps * np.sqrt(1.0 + 1.0 / n_d)
            pred = (pm - half, pm + half)

        _in_brush = pg.mkBrush(_accent)
        _out_brush = pg.mkBrush('#d03030')
        brushes = [_out_brush if pred is not None
                   and not (pred[0] <= p[1] <= pred[1]) else _in_brush
                   for p in inc]
        scat_in.setData([p[0] for p in inc], [p[1] for p in inc],
                        brush=brushes)
        scat_out.setData([p[0] for p in exc], [p[1] for p in exc])
        for x, y, sta in inc + exc:
            tl = pg.TextItem(sta, color=theme.get('FG_DIM'), anchor=(0.5, 1.4))
            tl.setFont(QFont("Arial", 9))
            tl.setPos(x, y)
            plot.addItem(tl)
            sta_labels.append(tl)

        vals = [p[1] for p in inc]
        if pred is not None:
            band.setRegion(pred)
            band.show()
        else:
            band.hide(); band_label.hide()
        if len(vals) >= 1:
            med_line.setValue(float(np.median(vals)))
            med_line.show()
        else:
            med_line.hide()

        allpts = inc + exc
        xmax = None
        if allpts:
            xs = [p[0] for p in allpts]; ys = [p[1] for p in allpts]
            xpad = max(0.5, (max(xs) - min(xs)) * 0.08)
            ypad = max(0.15, (max(ys) - min(ys)) * 0.15)
            plot.setXRange(min(xs) - xpad, max(xs) + xpad)
            plot.setYRange(min(ys) - ypad, max(ys) + ypad)
            xmax = max(xs) + xpad
        if pred is not None and xmax is not None:
            band_label.setPos(xmax, pred[1])
            band_label.show()
        else:
            band_label.hide()

        # 95% CI on the network mean over the actually-included stations
        # (t-based; hidden below _MIN_STAT_N — see prediction band note).
        st = _stats()
        if st["n"] >= _MIN_STAT_N and st["std"] is not None \
                and xmax is not None:
            ci = float(t_dist.ppf(0.975, st["n"] - 1)) \
                * st["std"] / np.sqrt(st["n"])
            ci_lo_line.setValue(st["mean"] - ci)
            ci_hi_line.setValue(st["mean"] + ci)
            ci_label.setPos(xmax, st["mean"] + ci)
            ci_lo_line.show(); ci_hi_line.show(); ci_label.show()
        else:
            ci_lo_line.hide(); ci_hi_line.hide(); ci_label.hide()

    # ── Attenuation QC plot (left panel) ──────────────────────────────────
    # Measured log-amplitude term vs Δ against the theoretically expected
    # curve  term_exp(Δ) = mb_net − unit_offset − Q(Δ,h).  Residuals
    # (≡ station mb − mb_net) drive percentile bands in the PSD-CDF colors
    # (descriptive) and a t-based 95% prediction interval (dot-dashed —
    # the red rule, identical to the mb plot's gray band).  Slaved to the
    # Method combo, so the expected curve is always theoretically
    # grounded in the selected method's correction table.
    _PCT_BANDS = [((5.0, 95.0), '#99c7ec'),
                  ((20.0, 80.0), '#fffad2'),
                  ((40.0, 60.0), '#f5a275')]

    def _atten_rows(m, o):
        """QC points from the SAME rows as the magnitude table — band
        re-measurements, phase/unit/Δ gates and the analyst's manual Use
        checkboxes all flow through _rows, so the two plots and the
        network mb can never drift apart."""
        depth = float(o.get("depth") or 0.0)
        d_lo = float(m["_deltas"][0]); d_hi = float(m["_deltas"][-1])
        d_min = min(max(float(m.get("default_delta_min", d_lo)),
                        d_lo), d_hi)
        off = float(m["unit_offset"])
        pts = [dict(sta=r["sta"], delta=r["delta"], mb=r["mb"],
                    term=r["mb"] - off - r["P"], inc=r["include"])
               for r in _rows
               if r["mb"] is not None and r["delta"] is not None]
        return pts, (d_min, d_hi), depth

    def _arefresh(*_):
        aplot.clear()
        o = _origin[0]
        if o is None:
            ainfo.setText("")
            aleg.setVisible(False)
            return
        m = _method()
        aplot.setLabel(
            'left',
            ("log\u2081\u2080(Vmax/2\u03c0)  [nm/s]"
             if m.get("measure") == "V_over_2pi"
             else "log\u2081\u2080(A/T)  [nm/s]"),
            color=theme.get('AXIS_TEXT'), size='9pt')
        pts, (d_min, d_hi), depth = _atten_rows(m, o)
        inc = [p for p in pts if p["inc"]]
        exc = [p for p in pts if not p["inc"]]
        if not inc:
            ainfo.setText("no default-included rows for this method")
            aleg.setVisible(False)
            return
        mb_net = float(np.mean([p["mb"] for p in inc]))
        base = mb_net - float(m["unit_offset"])

        # Expected curve (NaN across table gaps breaks the line).
        xs = np.linspace(d_min, d_hi, 400)
        yexp = np.array(
            [base - q if (q := method_correction(m, x, depth))
             is not None else np.nan for x in xs])

        resid = np.array([p["mb"] - mb_net for p in inc])
        out_lo = out_hi = None
        if len(inc) >= _MIN_STAT_N:
            for (plo, phi), col in _PCT_BANDS:
                qlo, qhi = np.percentile(resid, [plo, phi])
                c_lo = pg.PlotCurveItem(xs, yexp + qlo, pen=None)
                c_hi = pg.PlotCurveItem(xs, yexp + qhi, pen=None)
                fill = pg.FillBetweenItem(c_lo, c_hi,
                                          brush=pg.mkBrush(col))
                fill.setZValue(-20)
                aplot.addItem(fill)
            # Red rule: the SAME t-based 95% prediction interval as
            # the magnitude plot's gray band, so both plots flag the
            # same stations.  The percentile bands above are purely
            # descriptive (empirical CDF — the worst decile always
            # pokes out of 5–95% by construction).
            half = (float(t_dist.ppf(0.975, len(inc) - 1))
                    * float(np.std(resid, ddof=1))
                    * float(np.sqrt(1.0 + 1.0 / len(inc))))
            out_lo, out_hi = -half, half
            _pb_pen = pg.mkPen('#555555', width=1,
                               style=Qt.PenStyle.DashDotLine)
            aplot.addItem(pg.PlotCurveItem(xs, yexp + half,
                                           pen=_pb_pen))
            aplot.addItem(pg.PlotCurveItem(xs, yexp - half,
                                           pen=_pb_pen))
        aplot.addItem(pg.PlotCurveItem(
            xs, yexp, pen=pg.mkPen('#404040', width=2)))

        _inb = pg.mkBrush(_accent)
        _outb = pg.mkBrush('#d03030')
        brushes = [_outb if out_lo is not None
                   and not (out_lo <= p["mb"] - mb_net <= out_hi)
                   else _inb for p in inc]
        sc_in = pg.ScatterPlotItem(
            [p["delta"] for p in inc], [p["term"] for p in inc],
            size=9, brush=brushes, pen=pg.mkPen('#000000'))
        sc_ex = pg.ScatterPlotItem(
            [p["delta"] for p in exc], [p["term"] for p in exc],
            size=9, symbol='x', pen=pg.mkPen('#888888', width=2),
            brush=None)
        aplot.addItem(sc_in); aplot.addItem(sc_ex)
        for p in inc + exc:
            tl = pg.TextItem(p["sta"], color=theme.get('FG_DIM'),
                             anchor=(0.5, 1.4))
            tl.setFont(QFont("Arial", 9))
            tl.setPos(p["delta"], p["term"])
            aplot.addItem(tl)
        aleg.setVisible(out_lo is not None)
        _bands_txt = ("   red: outside 95% prediction (dot-dashed)"
                      if out_lo is not None
                      else f"   n < {_MIN_STAT_N} — no bands")
        ainfo.setText(
            f"expected: mb_net \u2212 Q(\u0394, h={depth:.0f} km)"
            f"{_bands_txt}")

    def _reload(*_):
        # Amps/arrivals may have changed — cached broadband traces and
        # re-measurements keyed on ampid could be stale.
        _bb_cache.clear()
        _remeas_cache.clear()
        _load_origin()
        _rebuild()
        n_gate = len(_all_amps)
        stat_lbl.setText(
            f"{n_gate} assoc-gated amplitude row(s) for orid "
            f"{_current_orid()}.")

    def _rebuild(*_):
        try:
            _build_rows()
        except MagMethodError as e:
            stat_lbl.setText(str(e).split('\n')[0])
        _refresh_table()
        _refresh_net()
        _refresh_plot()
        _arefresh()

    def _on_item_changed(item):
        if _loading[0] or item.column() != 0:
            return
        i = item.row()
        if 0 <= i < len(_rows) and _rows[i]["mb"] is not None:
            _rows[i]["include"] = (
                item.checkState() == Qt.CheckState.Checked)
            if _rows[i]["include"]:
                _excluded.discard(_rows[i]["ampid"])
                if _rows[i].get("pgated"):
                    _phase_incl.add(_rows[i]["ampid"])
            else:
                _excluded.add(_rows[i]["ampid"])
                _phase_incl.discard(_rows[i]["ampid"])
            _refresh_residuals()
            _refresh_net()
            _refresh_plot()
            _arefresh()

    def _on_method_changed(*_):
        _apply_method_gate()
        _apply_band_gate()
        orig_mb_chk.setChecked(bool(_method().get("origin_mb")))
        _refresh_atype_lbl()
        _rebuild()

    orig_mb_chk.setChecked(bool(_method().get("origin_mb")))

    tbl.itemChanged.connect(_on_item_changed)
    orig_combo.currentIndexChanged.connect(_reload)
    meth_combo.currentIndexChanged.connect(_on_method_changed)
    dmin_spin.valueChanged.connect(_rebuild)
    dmax_spin.valueChanged.connect(_rebuild)
    apply_btn.clicked.connect(_rebuild)

    def _accept():
        o = _origin[0]
        st = _stats()
        if o is None or st["n"] == 0:
            stat_lbl.setText("Nothing to accept — no included station mb.")
            return
        # Amptype is fixed by the method, so the result always carries the
        # method's magtype.
        magtype = _method().get("magtype", "mb")[:6]
        stamags = []
        for r in _rows:
            if r["mb"] is None:
                continue
            stamags.append(dict(
                ampid=r["ampid"], sta=r["sta"], arid=r["arid"],
                phase=r["phase"], delta=r["delta"],
                magnitude=r["mb"],
                magres=r["mb"] - st["mean"],
                magdef='d' if r["include"] else 'n'))
        m = _method()
        magid = db.save_network_mb(
            orid=o["orid"], evid=o.get("evid") or -1,
            magtype=magtype, magnitude=st["mean"],
            uncertainty=st["std"], nsta=st["n"], stamags=stamags,
            mmodel=m["name"][:15],
            set_origin_mb=orig_mb_chk.isChecked())
        _bnote = (f"  [band {_band()[0]:g}-{_band()[1]:g} Hz — "
                  f"stored amplitude rows unchanged]"
                  if _band_custom() else "")
        stat_lbl.setText(
            f"Saved magid {magid}: {magtype} {st['mean']:.2f} "
            f"± {st['std']:.2f} (n={st['n']}) → orid {o['orid']}.{_bnote}")
        set_status(
            f"Network {magtype} {st['mean']:.2f} ± {st['std']:.2f} "
            f"(n={st['n']}) saved for orid {o['orid']}.")
        _s = _sigs_ref()
        if _s is not None:
            _s.origin_changed.emit()

    accept_btn.clicked.connect(_accept)

    def _update_amps():
        """
        Persist the custom-band re-measurements: update-in-place per
        ampid (amp/per/amptime/snr).  Rows that failed to re-measure are
        skipped, preserving the analyst's original measurement.  The row
        set is fixed 1:1 by the existing hand measurements — nothing is
        inserted or deleted, so ampid/arid references stay intact.
        """
        band = _band()
        rows_r = [r for r in _rows if r.get("remeas")]
        if not rows_r:
            return
        n_skip = sum(1 for r in _rows
                     if (r.get("reason") or "").startswith("re-meas:"))
        _skip_txt = (f"\n{n_skip} row(s) could not be re-measured and "
                     f"will be left untouched." if n_skip else "")
        box = QMessageBox(dlg)
        box.setWindowTitle("Update Amplitudes")
        box.setText(
            f"Overwrite {len(rows_r)} stored amplitude row(s) with the "
            f"{band[0]:g}-{band[1]:g} Hz re-measurements?{_skip_txt}")
        box.setStandardButtons(QMessageBox.StandardButton.Ok
                               | QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Ok:
            return
        n_upd = 0
        for r in rows_r:
            res = _remeas_cache.get((r["ampid"], band))
            if not res or res.get("error"):
                continue
            db.update_amplitude(r["ampid"], {
                'amp':     round(float(res['amp']), 6),
                'per':     round(float(res.get('per', -1.0)), 4)
                           if res.get('per', -1.0) > 0 else -1.0,
                'amptime': round(float(res.get('amptime', -1.0)), 3)
                           if res.get('amptime', -1.0) > 0 else -1.0,
                'snr':     round(float(res.get('snr', -1.0)), 3)
                           if res.get('snr', -1.0) > 0 else -1.0,
            })
            n_upd += 1
        _s = _sigs_ref()
        if _s is not None:
            _s.amplitudes_changed.emit()   # triggers _reload here + elsewhere
        # After the reload so the message survives _reload's status text.
        stat_lbl.setText(
            f"Updated {n_upd} amplitude row(s) → band "
            f"{band[0]:g}-{band[1]:g} Hz."
            + (f"  {n_skip} skipped (not re-measurable)." if n_skip else ""))

    upd_btn.clicked.connect(_update_amps)

    _s = _sigs_ref()
    if _s is not None:
        connect_until_closed(dlg, _s.arrivals_changed, _reload)
        connect_until_closed(dlg, _s.amplitudes_changed, _reload)

    _reload()
    dlg.show()
