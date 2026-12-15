# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/correlate_dialog.py — Waveform cross-correlation measurement.

Measures normalized cross-correlation between traces inside the
dual-cursor window (the dual cursor MUST be present — placing it is the
analyst's conscious choice of what to correlate).  Two modes:

  Reference — every pooled trace vs. one reference trace.  Results
              table: max CC, lag at peak (sub-sample parabolic
              refinement), z-quality of the peak (peak−median)/MAD of
              the CC function, relative amplitude (LSQ scale factor)
              and its log10 (relative magnitude), matched origin mag.
  Matrix    — all pairs, drawn as an N×N heatmap (orderable by loaded
              order, magnitude, or max CC vs reference).

Align by Lag folds the measured reference-mode lags into each trace's
_time_shift, snapping waveforms into sample-precise alignment on top of
Align on Pick / relative alignment.  Undo = realign from the View menu.

The correlation window is applied per-trace in the current alignment
frame: in relative / pick alignment the cursor's (x0, x1) are per-trace
offsets, in absolute mode they are epoch times shared by all traces.
Targets are padded ±max-lag so energy slightly outside the window can
still be found.  Each trace is demeaned, detrended, tapered and zero-phase
bandpassed (default 0.5–5.0 Hz) on a padded span, THEN cut to the window,
so every window shares one filter response.  Pools that mix sample rates
are brought to the lowest rate (band capped below its Nyquist) instead of
skipping pairs.  The Station list has one entry per sensor channel
(NET.STA.LOC.CHAN); each is an independent run on that channel alone.
Narrow the top corner (~3 Hz) to judge family similarity across
magnitudes; keep it wide when you care about precise lags.

Per-channel CC traces are computed individually so a future 3C mode can
average them (smoother CC, more degrees of freedom); v1 exposes the
single-channel (vertical) case.
"""
import numpy as np
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget, QHeaderView, QAbstractItemView,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..constants import DEBUG as _DEBUG
from ..dsp import slot_id


def _norm_xcorr(target, template):
    """Normalized sliding cross-correlation ('valid'), obspy if present."""
    try:
        from obspy.signal.cross_correlation import correlate_template
        return correlate_template(target, template, mode='valid',
                                  normalize='full', demean=True)
    except Exception:
        pass
    # Manual fallback — same definition (Pearson CC at each shift).
    a = np.asarray(template, dtype=np.float64)
    b = np.asarray(target, dtype=np.float64)
    m, n = len(a), len(b)
    if n < m:
        return np.zeros(0)
    a = a - a.mean()
    na = np.sqrt((a * a).sum())
    out = np.empty(n - m + 1)
    csum = np.concatenate(([0.0], np.cumsum(b)))
    csq = np.concatenate(([0.0], np.cumsum(b * b)))
    num = np.correlate(b, a, mode='valid')
    for i in range(n - m + 1):
        s = csum[i + m] - csum[i]
        ss = csq[i + m] - csq[i]
        var = ss - s * s / m
        nb = np.sqrt(var) if var > 0 else 0.0
        out[i] = num[i] / (na * nb) if na > 0 and nb > 0 else 0.0
    return out


def _peak_subsample(cc, i):
    """Parabolic sub-sample refinement of the CC peak at index i.
    Returns (di, cc_refined) with di in (-0.5, 0.5) samples."""
    if i <= 0 or i >= len(cc) - 1:
        return 0.0, float(cc[i])
    y0, y1, y2 = float(cc[i - 1]), float(cc[i]), float(cc[i + 1])
    den = y0 - 2.0 * y1 + y2
    if den == 0.0:
        return 0.0, y1
    di = 0.5 * (y0 - y2) / den
    di = max(-0.5, min(0.5, di))
    return di, y1 - 0.25 * (y0 - y2) * di


def correlate_dialog():
    """Non-blocking cross-correlation measurement dialog."""
    from ..plot.canvas import set_status
    if not _st.state["unique_traces"]:
        set_status("Load data before opening the Correlate dialog.")
        return
    if _st._dual_region[0] is None:
        set_status("Correlate: place a dual-line cursor around the window "
                   "to correlate first (press 'd').")
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Correlate")
    from ..plot.export import install_capture
    install_capture(dlg, "correlate")
    dlg.resize(900, 760)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)
    mono = QFont("Arial", 12)

    def _lbl(text):
        l = QLabel(text)
        l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    def _entry(default, w=90):
        e = QLineEdit(default)
        e.setFont(mono)
        e.setFixedWidth(w)
        e.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 6px;")
        return e

    def _combo(items):
        c = QComboBox()
        c.addItems(items)
        c.setFont(mono)
        c.setStyleSheet(
            f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:3px 6px; }}"
            f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; "
            f"selection-background-color:{theme.get('ACCENT')}; }}")
        return c

    def _btn(text, w=None):
        b = QPushButton(text)
        b.setFont(QFont("Arial", 12, QFont.Weight.Bold))
        if w:
            b.setFixedWidth(w)
        b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 10px;")
        return b

    # ── Pool: Station combo (station-level, loc/epoch agnostic), else
    #    viewer selection (2+, one NET.LOC.CHAN), else all traces of the
    #    reference's NET.LOC.CHAN group ──────────────────────────────────
    def _pool_traces():
        unique = _st.state["unique_traces"]
        want = sta_box.currentData() if sta_box.count() else None
        if want is not None:
            # Exactly one sensor channel — never pooled across locations
            pool = [t for t in unique
                    if (t.stats.network, t.stats.station,
                        (t.stats.location or '').strip(),
                        t.stats.channel) == want]
            if len(pool) < 2:
                return None, f"{'.'.join(want)}: fewer than 2 traces loaded."
            return pool, None
        sel = _st.state.get("selected_traces") or set()
        pool = [t for t in unique if slot_id(t) in sel]
        if len(pool) >= 2:
            groups = {(t.stats.network, t.stats.location, t.stats.channel)
                      for t in pool}
            if len(groups) > 1:
                return None, ("Selection mixes channels — select lanes of "
                              "one NET.LOC.CHAN group (or clear it).")
            return pool, None
        # No usable selection: pool every trace sharing the group of the
        # (single) selected trace, else of the first loaded trace.
        anchor = pool[0] if pool else unique[0]
        g = (anchor.stats.network, anchor.stats.location, anchor.stats.channel)
        pool = [t for t in unique
                if (t.stats.network, t.stats.location, t.stats.channel) == g]
        if len(pool) < 2:
            return None, "Need 2+ traces of one NET.LOC.CHAN to correlate."
        return pool, None

    # ── Controls row 1: station + reference + window readout ─────────────
    r1w = QWidget(); r1w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r1 = QHBoxLayout(r1w); r1.setContentsMargins(0, 0, 0, 0); r1.setSpacing(8)
    r1.addWidget(_lbl("Station:"))
    sta_box = _combo([])
    sta_box.setToolTip(
        "Pool scope — one sensor channel (NET.STA.LOC.CHAN) per entry;\n"
        "each choice is an independent run on that channel's traces only\n"
        "(IU.COLA.00.BHZ and IU.COLA.10.BHZ are separate).  '(auto)' keeps\n"
        "the classic behavior: the viewer selection, else the reference's\n"
        "NET.LOC.CHAN group.")
    sta_box.addItem("(auto — selection / group)", None)
    for _k in sorted({(t.stats.network, t.stats.station,
                       (t.stats.location or '').strip(), t.stats.channel)
                      for t in _st.state["unique_traces"]}):
        sta_box.addItem(".".join(_k), _k)
    r1.addWidget(sta_box)
    r1.addWidget(_lbl("Reference:"))
    ref_box = _combo([])
    ref_box.setMinimumWidth(280)
    ref_box.setToolTip(
        "Template trace: its dual-cursor window is the wavelet every\n"
        "other pooled trace is correlated against (reference mode) and\n"
        "the anchor row/column of the matrix ordering.  Defaults to the\n"
        "selected viewer lane.")
    r1.addWidget(ref_box)
    win_lbl = _lbl("")
    r1.addWidget(win_lbl)
    r1.addStretch(1)
    outer.addWidget(r1w)

    def _ids_suffix(t):
        """'  ·  WFID n  ORID m,…' for a pooled trace — wftag provenance,
        session tr._orid, and assocs of the arrivals picked on its slot."""
        from ..picks import _get_wftag_map, _get_assoc_map
        wfid = getattr(t, '_wfid', None)
        orids = set()
        if wfid:
            orids |= {int(o) for o in _get_wftag_map().get(int(wfid), ())}
        _o = getattr(t, '_orid', None)
        if _o is not None:
            orids.add(int(_o))
        sid = slot_id(t)
        amap = _get_assoc_map()
        for p in _st._db_picks:
            if p.get('slot_id') == sid and p.get('arid') is not None:
                orids |= {int(o) for o in amap.get(int(p['arid']), ())}
        parts = []
        if wfid:
            parts.append(f"WFID {int(wfid)}")
        if orids:
            parts.append("ORID " + ",".join(str(o) for o in sorted(orids)))
        return ("  ·  " + "  ".join(parts)) if parts else ""

    def _fill_ref_box():
        pool, err = _pool_traces()
        ref_box.blockSignals(True)
        ref_box.clear()
        if err:
            ref_box.addItem("(no pool)")
            ref_box.blockSignals(False)
            return
        sel = _st.state.get("selected_traces") or set()
        idx = 0
        for i, t in enumerate(pool):
            ref_box.addItem(
                f"{t.id}  {str(t.stats.starttime)[:19]}"
                f"{_ids_suffix(t)}", slot_id(t))
            if slot_id(t) in sel and idx == 0:
                idx = i
        ref_box.setCurrentIndex(idx)
        ref_box.blockSignals(False)

    _fill_ref_box()
    _pool0, err0 = _pool_traces()
    sta_box.currentIndexChanged.connect(lambda _i: _fill_ref_box())

    # ── Controls row 2: band, max lag, buttons ───────────────────────────
    r2w = QWidget(); r2w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r2 = QHBoxLayout(r2w); r2.setContentsMargins(0, 0, 0, 0); r2.setSpacing(8)
    r2.addWidget(_lbl("Bandpass (Hz):"))
    f0_entry = _entry("0.5", 60)
    f1_entry = _entry("5.0", 60)
    _band_tip = (
        "Zero-phase Butterworth bandpass applied to copies before\n"
        "correlating.  Trade-off: a LOWER top corner (~3 Hz) raises CC\n"
        "between events of different magnitude (their spectra differ\n"
        "above the smaller event's corner frequency) — use it to judge\n"
        "family similarity.  A WIDER band (5 Hz+) sharpens the CC peak —\n"
        "use it when you care about precise lags (Align by Lag, pick\n"
        "corrections).")
    f0_entry.setToolTip(_band_tip); f1_entry.setToolTip(_band_tip)
    r2.addWidget(f0_entry); r2.addWidget(_lbl("–")); r2.addWidget(f1_entry)
    r2.addWidget(_lbl("Max lag (s):"))
    lag_entry = _entry("2.0", 60)
    lag_entry.setToolTip(
        "Lag search half-range: each target window is padded ±this many\n"
        "seconds so energy slightly offset from the cursor window can\n"
        "still find its CC peak.")
    r2.addWidget(lag_entry)
    ref_btn = _btn("Correlate")
    ref_btn.setToolTip(
        "Reference mode: correlate every pooled trace against the\n"
        "reference trace's dual-cursor window.  Fills the results table.")
    mat_btn = _btn("Matrix")
    mat_btn.setToolTip(
        "Matrix mode: all trace pairs (N·(N−1)/2), drawn as an N×N\n"
        "heatmap in the Matrix tab.")
    r2.addWidget(ref_btn); r2.addWidget(mat_btn)
    r2.addStretch(1)
    outer.addWidget(r2w)

    # ── Controls row 3: multi-band scan ──────────────────────────────────
    r3w = QWidget(); r3w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r3 = QHBoxLayout(r3w); r3.setContentsMargins(0, 0, 0, 0); r3.setSpacing(8)
    scan_chk = QCheckBox("Band scan")
    scan_chk.setFont(mono)
    scan_chk.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    scan_chk.setToolTip(
        "Run reference-mode Correlate once per listed band, rank the\n"
        "bands by how many traces reach CC ≥ threshold (the population\n"
        "of significant correlations), and keep EVERY band's results —\n"
        "the View combo switches between them without recomputing.\n"
        "The winning band is shown first and written into the Bandpass\n"
        "boxes.  Note: the population winner is usually a LOWER band\n"
        "(family similarity); re-run wide on the winners when you need\n"
        "precise lags for Align by Lag.")
    r3.addWidget(scan_chk)
    r3.addWidget(_lbl("Bands (Hz):"))
    bands_entry = _entry(
        "0.5-2, 1-4, 2-8, 0.5-5, 2-4, 3-6, 4-8, 2-5, 2-6, 2-7", 300)
    bands_entry.setToolTip(
        "Comma-separated passbands to scan, each lo-hi in Hz.\n"
        "Edit freely, e.g.:  0.5-2, 1-3, 2-8, 4-16")
    r3.addWidget(bands_entry)
    r3.addWidget(_lbl("CC ≥"))
    thr_entry = _entry("0.5", 50)
    thr_entry.setToolTip(
        "Significance threshold: a trace counts toward a band's\n"
        "population when its max CC meets or exceeds this value.")
    r3.addWidget(thr_entry)
    r3.addWidget(_lbl("View:"))
    band_box = _combo([])
    band_box.setMinimumWidth(230)
    band_box.setToolTip(
        "Scanned bands ranked by significant population (n ≥ threshold,\n"
        "then median CC of that set).  Switching swaps the results\n"
        "table/plots to that band's cached run — nothing is recomputed\n"
        "or discarded.")
    band_box.setEnabled(False)
    r3.addWidget(band_box)
    r3.addStretch(1)
    outer.addWidget(r3w)

    # ── Status ───────────────────────────────────────────────────────────
    stat_lbl = _lbl("Place the dual cursor, choose reference, Correlate.")
    outer.addWidget(stat_lbl)

    # ── Tabs: Results (table + CC plot) / Matrix / Plots ─────────────────
    tabs = QTabWidget()
    tabs.setStyleSheet(
        f"QTabWidget::pane {{ border:1px solid {theme.get('BORDER')}; }}"
        f"QTabBar::tab {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; padding:4px 12px; }}"
        f"QTabBar::tab:selected {{ background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for('ACCENT')}; }}")
    outer.addWidget(tabs, stretch=1)

    # Results tab: table on top, Max CC vs origin time below
    res_w = QWidget(); res_l = QVBoxLayout(res_w)
    res_l.setContentsMargins(4, 4, 4, 4); res_l.setSpacing(4)
    _COLS = ("Trace", "Start", "CC", "Lag (s)", "z", "RelAmp", "ΔM", "M")
    table = QTableWidget(0, len(_COLS))
    table.setHorizontalHeaderLabels(_COLS)
    table.setFont(QFont("Courier", 11))
    table.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; gridline-color:{theme.get('BORDER')}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"color:{theme.get('FG_DIM')}; border:none; padding:3px; }}")
    table.setSortingEnabled(True)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.ResizeMode.Stretch)
    table.setToolTip(
        "One row per pooled trace vs. the reference.\n"
        "CC — max normalized correlation (−1…1)\n"
        "Lag — seconds the trace's waveform is LATE relative to the\n"
        "      reference frame (sub-sample refined); Align by Lag\n"
        "      removes exactly this\n"
        "z — peak quality: (peak − median)/MAD of the CC function.\n"
        "      High z = sharp, believable peak; low z = the 'peak' is\n"
        "      barely above the ambient CC level, distrust the lag\n"
        "RelAmp — least-squares amplitude scale vs. the reference\n"
        "ΔM — log10(RelAmp): relative magnitude vs. the reference\n"
        "M — matched origin magnitude (event bar rule)\n"
        "Click a row to highlight it in the plot below and select the lane.")
    res_l.addWidget(table, stretch=3)
    res_pw = pg.PlotWidget(axisItems={'bottom': pg.DateAxisItem(utcOffset=0)})
    res_pw.setBackground(theme.get('BG_PANEL'))
    res_pw.setLabel('bottom', 'Origin time (UTC)')
    res_pw.setLabel('left', 'Max CC')
    res_pw.showGrid(x=True, y=True, alpha=0.2)
    res_pw.setToolTip(
        "Max CC vs. matched origin time (trace start when no origin is\n"
        "linked).  Colored by dendrogram family once Matrix has run —\n"
        "drag the gold cut line to re-color.  Star = reference.  Click a\n"
        "point to select its row and lane.")
    res_l.addWidget(res_pw, stretch=2)
    tabs.addTab(res_w, "Results")

    # Matrix tab
    mat_w = QWidget(); mat_l = QVBoxLayout(mat_w)
    mat_l.setContentsMargins(4, 4, 4, 4); mat_l.setSpacing(4)
    ord_row = QWidget(); ord_row.setStyleSheet(
        f"background:{theme.get('BG_PANEL')};")
    ord_l = QHBoxLayout(ord_row); ord_l.setContentsMargins(0, 0, 0, 0)
    ord_l.addWidget(_lbl("Order:"))
    ord_box = _combo(["Loaded order", "Magnitude", "Max CC vs reference",
                      "Dendrogram"])
    ord_box.setToolTip(
        "Row/column ordering of the heatmap.  Magnitude ordering shows\n"
        "whether similarity fades as Δmag grows; CC ordering clusters\n"
        "the family into blocks; Dendrogram ordering matches the tree,\n"
        "so each family is one block (strips = family colors).")
    ord_l.addWidget(ord_box)
    mat_hover = _lbl("")
    ord_l.addWidget(mat_hover)
    ord_l.addStretch(1)
    mat_l.addWidget(ord_row)
    mat_pw = pg.PlotWidget()
    mat_pw.setBackground(theme.get('BG_PANEL'))
    mat_pw.setLabel('bottom', 'Trace index')
    mat_pw.setLabel('left', 'Trace index')
    mat_img = pg.ImageItem()
    try:
        mat_img.setColorMap(pg.colormap.get('viridis'))
    except Exception:
        pass
    mat_pw.addItem(mat_img)
    mat_l.addWidget(mat_pw, stretch=1)
    tabs.addTab(mat_w, "Matrix")

    # Dendrogram tab — hierarchical clustering of the Matrix-mode CC matrix
    dend_w = QWidget(); dend_l = QVBoxLayout(dend_w)
    dend_l.setContentsMargins(4, 4, 4, 4); dend_l.setSpacing(4)
    dend_lbl = _lbl("Run Matrix first — the dendrogram clusters its "
                    "CC matrix (UPGMA, distance = 1 − CC).")
    dend_l.addWidget(dend_lbl)
    dend_row = QWidget(); dend_row.setStyleSheet(
        f"background:{theme.get('BG_PANEL')};")
    dend_rl = QHBoxLayout(dend_row); dend_rl.setContentsMargins(0, 0, 0, 0)
    dend_fit = _btn("Fit")
    dend_fit.setToolTip("Zoom back out to the whole tree.")
    dend_rl.addWidget(dend_fit)
    dend_rl.addWidget(_lbl("Linkage:"))
    _LINKS = ("average", "single", "complete")
    link_box = _combo(["Average (UPGMA)", "Single", "Complete"])
    link_box.setToolTip(
        "How the tree joins groups (distance = 1 − CC):\n"
        "Average — mean of all pairwise distances (UPGMA; default)\n"
        "Single — the CLOSEST pair: intuitive, but chains (A~B, B~C pulls\n"
        "         in C even if A and C differ)\n"
        "Complete — the FARTHEST pair: tight, conservative families\n"
        "Threshold… shows each method's cophenetic correlation (how well\n"
        "the tree preserves the actual CC distances).")
    dend_rl.addWidget(link_box)
    thr_btn = _btn("Threshold…")
    thr_btn.setToolTip(
        "Pop-up: number of families / clusters vs. the cut height (cophenetic\n"
        "distance) — drag its line to the inflection point; the dendrogram\n"
        "cut follows (and vice versa).")
    dend_rl.addWidget(thr_btn)
    dend_rl.addWidget(_lbl("Family:"))
    fam_box = _combo([])
    fam_box.setToolTip(
        "Family for 'Use family centre as reference' — at the current cut.\n"
        "Click a leaf (or its branch row) in the tree to choose it there.\n"
        "'Largest' is used when nothing is chosen.")
    dend_rl.addWidget(fam_box)
    fam_btn = _btn("Use family centre as reference")
    fam_btn.setToolTip(
        "Put the family's MEDOID — the member with the highest mean CC to\n"
        "the other members (from this Matrix run) — in the Reference box\n"
        "and select its lane.  Nothing is re-run: press Correlate, so the\n"
        "band and window stay your choice.  The family (and its centre)\n"
        "depend on the cut — drag the gold line and they follow.")
    fam_btn.setEnabled(False)
    dend_rl.addWidget(fam_btn)
    dend_hover = _lbl("Wheel / drag to zoom and pan — leaf labels thin out "
                      "to fit; hover a leaf for its label.")
    dend_rl.addWidget(dend_hover)
    dend_rl.addStretch(1)
    dend_l.addWidget(dend_row)
    dend_pw = pg.PlotWidget()
    dend_pw.setBackground(theme.get('BG_PANEL'))
    dend_pw.setLabel('bottom', 'Distance (1 − CC)')
    dend_pw.getAxis('bottom').enableAutoSIPrefix(False)
    # pyqtgraph drops ALL tick text when labels would fill >80% of the axis;
    # _dendro_ticks already thins them to ~20 px apart, so allow up to 95%
    dend_pw.getAxis('left').setStyle(textFillLimits=[(0, 0.95)])
    dend_pw.showGrid(x=True, alpha=0.2)
    dend_pw.setMouseEnabled(x=True, y=True)
    dend_pw.setToolTip(
        "Average-linkage (UPGMA) tree of the pairwise CC matrix.\n"
        "Leaves = traces (origin time + ORID); branches join at the\n"
        "1 − CC distance where clusters merge, so multiplet families\n"
        "hang together at small distances.  Drag the gold cut line:\n"
        "branches below it and the leaf color bar take each family's\n"
        "color (≥2 members); the same colors follow to Results, Plots\n"
        "and the Matrix strips.")
    dend_cut = pg.InfiniteLine(
        pos=0.3, angle=90, movable=True, bounds=(0.0, 2.0),
        pen=pg.mkPen(theme.get('WARNING'), width=2),
        hoverPen=pg.mkPen(theme.get('WARNING'), width=4))
    dend_l.addWidget(dend_pw, stretch=1)
    tabs.addTab(dend_w, "Dendrogram")

    # Plots tab: lag histogram + CC vs magnitude scatter
    plots_w = QWidget(); plots_l = QVBoxLayout(plots_w)
    plots_l.setContentsMargins(4, 4, 4, 4); plots_l.setSpacing(4)
    tz_row = QWidget(); tz_row.setStyleSheet(
        f"background:{theme.get('BG_PANEL')};")
    tz_l = QHBoxLayout(tz_row); tz_l.setContentsMargins(0, 0, 0, 0)
    tz_l.addWidget(_lbl("Hour-of-day time zone:"))
    tz_box = _combo([])
    tz_box.setToolTip(
        "Time zone for the hour-of-day histogram — daylight saving is applied\n"
        "per event date.  The first entry is guessed from the stations.")
    tz_l.addWidget(tz_box)
    tz_l.addStretch(1)
    plots_l.addWidget(tz_row)
    hist_pw = pg.PlotWidget()
    hist_pw.setBackground(theme.get('BG_PANEL'))
    hist_pw.setLabel('bottom', 'Lag (s)')
    hist_pw.setLabel('left', 'Count')
    hist_pw.setToolTip(
        "Distribution of measured lags — after Align on Pick this is the\n"
        "pick-error distribution: a tight spike at 0 means the picker\n"
        "(analyst, autopick, or bulletin) did well.  After Matrix the bars\n"
        "are stacked by dendrogram family (singletons gray) — the same\n"
        "colors as the tree; drag the cut line to re-split.")
    plots_l.addWidget(hist_pw, stretch=1)
    scat_pw = pg.PlotWidget()
    scat_pw.setBackground(theme.get('BG_PANEL'))
    scat_pw.setLabel('bottom', 'Origin magnitude')
    scat_pw.setLabel('left', 'Max CC')
    # CC is dimensionless 0-1 — stop pyqtgraph showing "(x0.001)" SI scaling
    scat_pw.getAxis('left').enableAutoSIPrefix(False)
    res_pw.getAxis('left').enableAutoSIPrefix(False)
    scat_pw.setToolTip(
        "Max CC vs. matched origin magnitude — does similarity to the\n"
        "reference fade as the magnitude difference grows?")
    plots_l.addWidget(scat_pw, stretch=1)
    hod_pw = pg.PlotWidget()
    hod_pw.setBackground(theme.get('BG_PANEL'))
    hod_pw.setLabel('bottom', 'Local hour of day')
    hod_pw.setLabel('left', 'Count')
    hod_pw.getAxis('bottom').setTicks([[(h, f"{h:02d}") for h in range(0, 25, 3)]])
    hod_pw.setToolTip(
        "Origin hour of day in the chosen local time zone, stacked by\n"
        "dendrogram family (singletons gray) — e.g. a mine's blasting\n"
        "window, and events outside it.")
    plots_l.addWidget(hod_pw, stretch=1)
    tabs.addTab(plots_w, "Plots")

    def _guess_tz():
        """IANA zone guessed from the loaded stations' mean position."""
        la, lo = [], []
        for t in _st.state.get("unique_traces", []):
            try:
                la.append(float(t.stats.sac["stla"]))
                lo.append(float(t.stats.sac["stlo"]))
            except (AttributeError, KeyError, TypeError):
                pass
        if not lo:
            return "UTC"
        lat, lon = float(np.mean(la)), float(np.mean(lo))
        if 18.0 <= lat <= 23.0 and -161.0 <= lon <= -154.0:
            return "Pacific/Honolulu"
        if lat >= 51.0 and lon <= -130.0:
            return "America/Anchorage"
        if 24.0 <= lat <= 50.0 and -125.0 <= lon <= -66.0:
            return ("America/New_York" if lon > -87.5 else
                    "America/Chicago" if lon > -101.0 else
                    "America/Denver" if lon > -114.5 else
                    "America/Los_Angeles")
        off = int(round(lon / 15.0))
        return "UTC" if off == 0 else f"Etc/GMT{-off:+d}"   # Etc sign is inverted

    _guess = _guess_tz()
    for _z in ([_guess] + [z for z in (
            "UTC", "America/Anchorage", "America/Los_Angeles", "America/Denver",
            "America/Phoenix", "America/Chicago", "America/New_York",
            "Pacific/Honolulu", "Europe/London", "Europe/Berlin",
            "Asia/Tokyo", "Australia/Sydney") if z != _guess]):
        tz_box.addItem(_z + ("  (from stations)" if _z == _guess else ""), _z)

    # ── Bottom row: Align by Lag, Sort viewer by CC, Export ──────────────
    bw = QWidget(); bw.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bl = QHBoxLayout(bw); bl.setContentsMargins(0, 0, 0, 0); bl.setSpacing(8)
    align_btn = _btn("Align by Lag")
    align_btn.setToolTip(
        "Fold each trace's measured lag into its time shift so the\n"
        "waveforms line up at sample precision (the picks were only as\n"
        "good as the analyst's hand).  Undo: realign from the View menu\n"
        "(Align on Pick / Relative / Absolute).")
    sortcc_btn = _btn("Sort Viewer by CC")
    sortcc_btn.setToolTip(
        "Results tab: reorder the viewer lanes by max CC vs the reference,\n"
        "most similar first.\n"
        "Matrix / Dendrogram tab: reorder lanes in dendrogram order\n"
        "(families together, top to bottom as in the tree) and color each\n"
        "lane with its family color at the current cut — temporary; View ▸\n"
        "Color restores the normal colors.")
    export_btn = _btn("Export…")
    export_btn.setToolTip("Save the results table to a tab-separated file.")
    align_btn.setEnabled(False)
    sortcc_btn.setEnabled(False)
    export_btn.setEnabled(False)
    bl.addWidget(align_btn); bl.addWidget(sortcc_btn)
    bl.addWidget(export_btn); bl.addStretch(1)
    outer.addWidget(bw)

    # ── Shared state for a completed run ─────────────────────────────────
    _run = {"rows": [],      # list of result dicts (reference mode)
            "fam": {},       # sid -> family color at the dendrogram cut
            "otimes": {},    # sid -> matched origin time (else trace start)
            "mat": None,     # (N×N cc matrix, [sids], {sid: label})
            "mags": {},      # sid -> magnitude or None
            "win": None}     # (w0, w1, rel) the run used

    # ── Window / parameter parsing ───────────────────────────────────────
    def _cursor_win():
        """Dual-cursor window in the current alignment frame, or None."""
        reg = _st._dual_region[0]
        if reg is None:
            return None
        w0, w1 = sorted(float(v) for v in reg.getRegion())
        if w1 - w0 <= 0:
            return None
        rel = _st.state.get("_align_mode") == "relative"
        return w0, w1, rel

    def _upd_win_lbl():
        cw = _cursor_win()
        if cw is None:
            win_lbl.setText("→ no dual cursor")
            return
        w0, w1, rel = cw
        if rel:
            win_lbl.setText(f"→ window {w0:.2f}–{w1:.2f} s rel "
                            f"({w1 - w0:.1f} s)")
        else:
            win_lbl.setText(f"→ window {str(UTCDateTime(w0))[11:19]}–"
                            f"{str(UTCDateTime(w1))[11:19]} UTC "
                            f"({w1 - w0:.1f} s)")

    _upd_win_lbl()

    def _params():
        """Parse band + max lag; returns (f0, f1, maxlag) or None."""
        try:
            f0, f1 = float(f0_entry.text()), float(f1_entry.text())
            maxlag = float(lag_entry.text())
        except ValueError:
            stat_lbl.setText("Bad bandpass / max-lag value.")
            return None
        if not (0 < f0 < f1) or maxlag <= 0:
            stat_lbl.setText("Need 0 < f0 < f1 and max lag > 0.")
            return None
        return f0, f1, maxlag

    def _trace_win(t, w0, w1, rel):
        # In relative/pick alignment plot x = epoch − _time_shift, so
        # epoch = x + _time_shift.
        if rel:
            shift = getattr(t, '_time_shift', float(t.stats.starttime))
            return w0 + shift, w1 + shift
        return w0, w1

    def _prep(t, a0, a1, f0, f1):
        """Window [a0, a1] of t, demeaned / detrended / tapered / zero-phase
        bandpassed and — when the pool mixes sample rates — brought to the
        run's common rate.  None if the window has no data.

        The filter runs on a PADDED span and the window is cut afterwards,
        so every window (reference, ±max-lag target, noise) carries the
        same filter response.  Cutting first gave each window its own taper
        and edge transients, which capped even identical waveforms well
        below CC = 1 at a 0.5 Hz corner.  The padded span is cached per
        trace and band for the run (Matrix reuses it for every pair)."""
        if float(t.stats.endtime) <= a0 or float(t.stats.starttime) >= a1:
            return None
        sr = _run.get("sr") or float(t.stats.sampling_rate)
        pad = max(5.0, 2.0 / f0)
        ext = _run.get("_ext", 0.0)

        def _make(s0, s1):
            w = t.copy()
            w.trim(UTCDateTime(s0), UTCDateTime(s1))
            if w.stats.npts < 8:
                return None
            w.detrend('demean')
            w.detrend('linear')
            w.taper(max_percentage=0.05)
            # corner below BOTH the native and the common Nyquist
            _f1 = min(f1, 0.45 * min(float(w.stats.sampling_rate), sr))
            if f0 < _f1:
                w.filter('bandpass', freqmin=f0, freqmax=_f1,
                         corners=4, zerophase=True)
            if abs(float(w.stats.sampling_rate) - sr) > 1e-6:
                # already band-limited below the new Nyquist
                ratio = float(w.stats.sampling_rate) / sr
                if abs(ratio - round(ratio)) < 1e-6 and round(ratio) > 1:
                    w.decimate(int(round(ratio)), no_filter=True)
                else:
                    w.interpolate(sr, method='lanczos', a=12)
            return w

        cache = _run.setdefault("_pcache", {})
        key = (slot_id(t), f0, f1, sr)
        got = cache.get(key)
        if got is None or not (got[0] <= a0 - pad and a1 + pad <= got[1]):
            s0, s1 = a0 - pad - ext, a1 + pad + ext
            w = _make(s0, s1)
            if w is None:
                return None
            got = (s0, s1, w)
            if ext > 0:
                cache[key] = got
        c = got[2].slice(UTCDateTime(a0), UTCDateTime(a1)).copy()
        return c if c.stats.npts >= 8 else None

    def _cc_metrics(cc, sr, maxlag):
        """Peak metrics from a 'valid' CC trace of a ±maxlag-padded
        target: (cc_max, lag_s, z)."""
        if len(cc) < 3:
            return None
        i = int(np.argmax(cc))
        di, ccr = _peak_subsample(cc, i)
        lag = (i + di) / sr - maxlag
        med = float(np.median(cc))
        mad = float(np.median(np.abs(cc - med))) * 1.4826
        z = (ccr - med) / mad if mad > 0 else 0.0
        return float(ccr), float(lag), float(z)

    def _pair_cc(ref_w, tgt, a0, a1, f0, f1, maxlag):
        """CC of one target trace against a prepared reference window.
        Returns (lags, cc) or None.  a0/a1 = the target's own un-padded
        window epochs (padding added here)."""
        sr = ref_w.stats.sampling_rate
        tw = _prep(tgt, a0 - maxlag, a1 + maxlag, f0, f1)
        if tw is None or abs(tw.stats.sampling_rate - sr) > 1e-6:
            return None
        cc = _norm_xcorr(tw.data.astype(np.float64),
                         ref_w.data.astype(np.float64))
        if len(cc) < 3:
            return None
        lags = np.arange(len(cc)) / sr - maxlag
        return lags, cc

    def _rel_amp(ref_w, tgt, a0, a1, f0, f1, lag):
        """LSQ amplitude scale of the target (shifted by lag) vs. the
        reference window."""
        tw = _prep(tgt, a0 + lag, a1 + lag, f0, f1)
        if tw is None:
            return None
        n = min(tw.stats.npts, ref_w.stats.npts)
        x = ref_w.data[:n].astype(np.float64)
        y = tw.data[:n].astype(np.float64)
        d = float(np.dot(x, x))
        return float(np.dot(x, y) / d) if d > 0 else None

    # Magnitude lookup — same rule as the event bar / Batch PSD.
    def _trace_mags(pool):
        db = _st._db[0]
        origins = []
        if db is not None:
            try:
                origins = db.get_origins()
            except Exception as e:
                if _DEBUG:
                    print(f"  [CORR] get_origins failed: {e}")
        _mag_cache = {}

        def _orig_mag(o):
            orid = int(o.get('orid', -1))
            if orid in _mag_cache:
                return _mag_cache[orid]
            m = None
            for _mk in ('mb', 'ms', 'ml'):
                _mv = o.get(_mk, -999.0)
                if _mv is not None and _mv != -999.0:
                    m = float(_mv)
                    break
            if m is None and db is not None:
                try:
                    nmags = db.get_netmag_for_origin(orid)
                    if nmags:
                        m = float(nmags[0].get('magnitude'))
                except Exception:
                    pass
            _mag_cache[orid] = m
            return m

        out = {}
        for t in pool:
            ts, te = float(t.stats.starttime), float(t.stats.endtime)
            mag = o_hit = None
            for o in origins:
                ot = float(o.get('time') or 0)
                if ts <= ot <= te:
                    if o_hit is None:
                        o_hit = ot
                    mag = _orig_mag(o)
                    if mag is not None:
                        o_hit = ot
                        break
            out[slot_id(t)] = mag
            # Origin time for the Results plot (trace start if none linked)
            _run["otimes"][slot_id(t)] = o_hit if o_hit is not None else ts
        return out

    def _run_setup(pool, w0, w1, rel, f0, f1, maxlag):
        """Per-run state: common sample rate and filter cache."""
        _run["_pcache"] = {}
        # cached span covers ±max-lag targets and rel-amp shifts
        _run["_ext"] = maxlag + 3.0
        _run["sr"] = min(float(t.stats.sampling_rate) for t in pool)
        rates = sorted({float(t.stats.sampling_rate) for t in pool})
        _run["_rate_note"] = (f" · rates {'/'.join(f'{r:g}' for r in rates)}"
                             f" → {_run['sr']:g} sps" if len(rates) > 1 else "")

    def _ref_trace(pool):
        want = ref_box.currentData()
        for t in pool:
            if slot_id(t) == want:
                return t
        return pool[0]

    # ── Reference mode ───────────────────────────────────────────────────
    def _run_ref_band(pool, ref, w0, w1, rel, f0, f1, maxlag, mags):
        """One reference-mode pass at one band.
        Returns (rows, n_skip) or None (no reference data)."""
        ra0, ra1 = _trace_win(ref, w0, w1, rel)
        ref_w = _prep(ref, ra0, ra1, f0, f1)
        if ref_w is None:
            return None
        rows, n_skip = [], 0
        for t in pool:
            sid = slot_id(t)
            if t is ref:
                rows.append({
                    "sid": sid, "trace": t, "cc": 1.0, "lag": 0.0,
                    "z": float('inf'), "amp": 1.0, "mag": mags.get(sid),
                    "is_ref": True})
                continue
            a0, a1 = _trace_win(t, w0, w1, rel)
            out = _pair_cc(ref_w, t, a0, a1, f0, f1, maxlag)
            if out is None:
                n_skip += 1
                continue
            met = _cc_metrics(out[1], ref_w.stats.sampling_rate, maxlag)
            if met is None:
                n_skip += 1
                continue
            ccm, lag, z = met
            amp = _rel_amp(ref_w, t, a0, a1, f0, f1, lag)
            rows.append({
                "sid": sid, "trace": t, "cc": ccm, "lag": lag, "z": z,
                "amp": amp, "mag": mags.get(sid), "is_ref": False})
        return rows, n_skip

    def _show_rows(rows):
        """Load one run's rows into _run and refresh table + plots."""
        _run["rows"] = rows
        _fill_table()
        _fill_plots()
        _fill_res_plot()
        _st.state["_last_cc"] = {r["sid"]: r["cc"] for r in rows}
        align_btn.setEnabled(True)
        sortcc_btn.setEnabled(True)
        export_btn.setEnabled(True)

    def _parse_bands():
        """Comma-separated 'lo-hi' band list → [(f0, f1), …] or None."""
        out = []
        for part in bands_entry.text().split(','):
            part = part.strip()
            if not part:
                continue
            try:
                lo, hi = (float(v) for v in part.split('-', 1))
            except ValueError:
                stat_lbl.setText(f"Bad band '{part}' — use lo-hi, e.g. 1-4.")
                return None
            if not (0 < lo < hi):
                stat_lbl.setText(f"Band '{part}': need 0 < lo < hi.")
                return None
            out.append((lo, hi))
        if not out:
            stat_lbl.setText("Band scan: no bands listed.")
            return None
        return out

    def _correlate_ref():
        pool, err = _pool_traces()
        if err:
            stat_lbl.setText(err)
            return
        cw = _cursor_win()
        if cw is None:
            stat_lbl.setText("Correlate: place a dual-line cursor around "
                             "the window first (press 'd').")
            return
        p = _params()
        if p is None:
            return
        f0, f1, maxlag = p
        w0, w1, rel = cw
        _run_setup(pool, w0, w1, rel, f0, f1, maxlag)
        ref = _ref_trace(pool)
        mags = _trace_mags(pool)
        _run["mags"] = mags
        _run["win"] = cw
        _wtxt = (f"{w0:.2f}–{w1:.2f} s rel" if rel
                 else f"{str(UTCDateTime(w0))[:19]}–{str(UTCDateTime(w1))[11:19]}")

        if not scan_chk.isChecked():
            # Single band — classic behavior
            _run["scan"] = None
            band_box.blockSignals(True)
            band_box.clear()
            band_box.setEnabled(False)
            band_box.blockSignals(False)
            out = _run_ref_band(pool, ref, w0, w1, rel, f0, f1, maxlag, mags)
            if out is None:
                stat_lbl.setText("Reference trace has no data in the window.")
                return
            rows, n_skip = out
            _show_rows(rows)
            stat_lbl.setText(
                f"Correlated {len(rows) - 1}/{len(pool) - 1} traces vs. "
                f"{ref.id} · win {_wtxt} · {f0:g}–{f1:g} Hz · ±{maxlag:g} s"
                + (f" · {n_skip} skipped (no data)" if n_skip else "")
                + _run["_rate_note"])
            tabs.setCurrentIndex(0)
            return

        # ── Band scan: one pass per band, ALL results kept ────────────────
        bands = _parse_bands()
        if bands is None:
            return
        try:
            thr = float(thr_entry.text())
        except ValueError:
            stat_lbl.setText("Bad CC threshold value.")
            return
        from PySide6.QtWidgets import QApplication
        scan = {}
        for bi, (bf0, bf1) in enumerate(bands):
            stat_lbl.setText(
                f"Band scan {bi + 1}/{len(bands)}: {bf0:g}–{bf1:g} Hz "
                f"({len(pool)} traces)…")
            QApplication.processEvents()
            out = _run_ref_band(pool, ref, w0, w1, rel, bf0, bf1, maxlag,
                                mags)
            if out is None:
                print(f"  [CORR] band {bf0:g}-{bf1:g} Hz: no reference "
                      f"data, skipped")
                continue
            rows, n_skip = out
            sig = [r["cc"] for r in rows if not r["is_ref"]
                   and r["cc"] >= thr]
            scan[(bf0, bf1)] = {
                "rows": rows, "n_skip": n_skip,
                "n_sig": len(sig),
                "med": float(np.median(sig)) if sig else 0.0}
        if not scan:
            stat_lbl.setText("Band scan: no band produced results.")
            return
        # Rank: population of significant CCs, then median CC of that set
        order = sorted(scan, key=lambda b: (-scan[b]["n_sig"],
                                            -scan[b]["med"]))
        _run["scan"] = scan
        band_box.blockSignals(True)
        band_box.clear()
        for b in order:
            s = scan[b]
            band_box.addItem(
                f"{b[0]:g}–{b[1]:g} Hz — {s['n_sig']}≥{thr:g} "
                f"(med {s['med']:.2f})", b)
        band_box.setEnabled(True)
        band_box.blockSignals(False)
        _apply_band(order[0])
        best = order[0]
        stat_lbl.setText(
            f"Band scan: best {best[0]:g}–{best[1]:g} Hz — "
            f"{scan[best]['n_sig']}/{len(pool) - 1} traces CC ≥ {thr:g} "
            f"(med {scan[best]['med']:.2f}) · vs. {ref.id} · win {_wtxt} · "
            f"±{maxlag:g} s · View combo switches bands." + _run["_rate_note"])
        tabs.setCurrentIndex(0)

    def _apply_band(b):
        """Swap the displayed results to band b's cached run."""
        scan = _run.get("scan") or {}
        s = scan.get(b)
        if s is None:
            return
        f0_entry.setText(f"{b[0]:g}")
        f1_entry.setText(f"{b[1]:g}")
        _show_rows(s["rows"])

    def _on_band_view(_i):
        b = band_box.currentData()
        if b is not None and _run.get("scan"):
            _apply_band(b)

    band_box.currentIndexChanged.connect(_on_band_view)

    def _fmt_item(val):
        it = QTableWidgetItem()
        if val is None:
            it.setData(Qt.ItemDataRole.DisplayRole, "—")
        elif val == float('inf'):
            it.setData(Qt.ItemDataRole.DisplayRole, "ref")
        else:
            it.setData(Qt.ItemDataRole.DisplayRole, round(float(val), 4))
        return it

    def _fill_table():
        table.setSortingEnabled(False)
        table.setRowCount(0)
        table.setRowCount(len(_run["rows"]))
        for r, row in enumerate(_run["rows"]):
            t = row["trace"]
            name = QTableWidgetItem(t.id + ("  ◀ ref" if row["is_ref"] else ""))
            name.setData(Qt.ItemDataRole.UserRole, row["sid"])
            table.setItem(r, 0, name)
            table.setItem(r, 1, QTableWidgetItem(
                str(t.stats.starttime)[:19]))
            table.setItem(r, 2, _fmt_item(row["cc"]))
            table.setItem(r, 3, _fmt_item(row["lag"]))
            table.setItem(r, 4, _fmt_item(None if row["is_ref"] else row["z"]))
            table.setItem(r, 5, _fmt_item(row["amp"]))
            dm = (None if row["amp"] is None or row["amp"] <= 0
                  else float(np.log10(row["amp"])))
            table.setItem(r, 6, _fmt_item(dm))
            table.setItem(r, 7, _fmt_item(row["mag"]))
        table.setSortingEnabled(True)
        table.sortByColumn(2, Qt.SortOrder.DescendingOrder)

    def _on_row_clicked(r, _c):
        it = table.item(r, 0)
        if it is None:
            return
        sid = it.data(Qt.ItemDataRole.UserRole)
        _highlight_res(sid)
        # Select the lane in the viewer
        try:
            from ..plot.canvas import set_trace_selection
            set_trace_selection({sid})
        except Exception as e:
            if _DEBUG:
                print(f"  [CORR] lane select swallowed: {e}")

    table.cellClicked.connect(_on_row_clicked)

    def _stacked_hist(pw, items, edges):
        """Histogram of (value, sid) items stacked by dendrogram family
        (largest at the bottom, singletons gray on top); one neutral color
        before any Matrix run.  Returns the number of families drawn."""
        centers, width = 0.5 * (edges[:-1] + edges[1:]), np.diff(edges)
        if _run["fam"]:
            groups = {}
            for v, sid in items:
                groups.setdefault(_run["fam"].get(sid, "#7a7a7a"), []).append(v)
            order = sorted((c for c in groups if c != "#7a7a7a"),
                           key=lambda c: -len(groups[c]))
            if "#7a7a7a" in groups:
                order.append("#7a7a7a")
        else:
            groups = {"#90a4ae": [v for v, _s in items]}
            order = ["#90a4ae"]
        base = np.zeros(len(centers))
        for c in order:
            h, _e = np.histogram(groups[c], bins=edges)
            if h.any():
                pw.addItem(pg.BarGraphItem(
                    x=centers, width=width, y0=base, height=h,
                    brush=pg.mkBrush(c),
                    pen=pg.mkPen(theme.get('BG_PANEL'), width=0.5)))
            base = base + h
        return len([c for c in order if c != "#7a7a7a"]) if _run["fam"] else 0

    def _fill_hod():
        """Hour-of-day (local) histogram of the run's origins by family."""
        hod_pw.clear()
        if _run["mat"] is not None:
            sids = list(_run["mat"][1])
        else:
            sids = [r["sid"] for r in _run["rows"]]
        ot = _run["otimes"]
        sids = [s for s in sids if s in ot]
        if not sids:
            hod_pw.setTitle("Hour of day — run Correlate or Matrix first")
            return
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        zname = tz_box.currentData() or "UTC"
        try:
            z = ZoneInfo(zname)
        except Exception:
            z, zname = timezone.utc, "UTC"
        items = []
        for sid in sids:
            dt = datetime.fromtimestamp(float(ot[sid]), tz=timezone.utc).astimezone(z)
            items.append((dt.hour + dt.minute / 60.0, sid))
        n_fam = _stacked_hist(hod_pw, items, np.arange(0.0, 25.0, 1.0))
        hod_pw.setXRange(0, 24, padding=0.01)
        hod_pw.setTitle(f"Origin hour of day ({zname}) — {len(items)} events"
                        + (f", stacked by family ({n_fam}, singletons gray)"
                           if n_fam else ""))

    tz_box.currentIndexChanged.connect(lambda _i: _fill_hod())

    def _fill_plots():
        rows = [r for r in _run["rows"] if not r["is_ref"]]
        hist_pw.clear()
        _fill_hod()
        if rows:
            lags = np.array([r["lag"] for r in rows])
            n_bins = max(10, min(50, len(lags) // 3 + 10))
            edges = np.histogram_bin_edges(lags, bins=n_bins)
            n_fam = _stacked_hist(hist_pw, [(r["lag"], r["sid"]) for r in rows],
                                  edges)
            hist_pw.setTitle(
                f"Lag distribution — median {np.median(lags):.3f} s, "
                f"spread (MAD) {np.median(np.abs(lags - np.median(lags))):.3f} s"
                + (f" — stacked by family ({n_fam} families, singletons gray)"
                   if n_fam else " — all traces (run Matrix to split by family)"))
        scat_pw.clear()
        pts = [(r["mag"], r["cc"], r["sid"]) for r in rows
               if r["mag"] is not None]
        if pts:
            xs, ys, ss = zip(*pts)
            scat_pw.addItem(pg.ScatterPlotItem(
                x=list(xs), y=list(ys), size=7, pen=pg.mkPen(None),
                brush=[_fam_brush(sid) for sid in ss]))
            ref_row = next((r for r in _run["rows"] if r["is_ref"]), None)
            if ref_row and ref_row["mag"] is not None:
                scat_pw.addLine(x=ref_row["mag"],
                                pen=pg.mkPen('#d62728', width=1,
                                             style=Qt.PenStyle.DashLine))
            scat_pw.setTitle(f"CC vs magnitude ({len(pts)} matched; dashed: "
                             "reference M)")
        else:
            scat_pw.setTitle("CC vs magnitude — no origin magnitudes matched")

    # ── Family colors (dendrogram cut) shared by every tab ───────────────
    _NO_FAM = (80, 140, 200, 200)      # before Matrix / not in the matrix

    def _fam_brush(sid):
        if not _run["fam"]:
            return pg.mkBrush(*_NO_FAM)
        # Matrix has run: family color, else singleton gray (lighter than
        # the dendrogram bar's so points stay visible on the dark panel)
        return pg.mkBrush(_run["fam"].get(sid, "#7a7a7a"))

    def _fill_res_plot():
        """Results tab: Max CC vs origin time, colored by family."""
        res_pw.clear()
        rows = _run["rows"]
        if not rows:
            return
        ot = _run["otimes"]
        pts = [r for r in rows if not r["is_ref"] and r["sid"] in ot]
        if pts:
            sc = pg.ScatterPlotItem(
                x=[ot[r["sid"]] for r in pts], y=[r["cc"] for r in pts],
                data=[r["sid"] for r in pts], size=8, pen=pg.mkPen(None),
                brush=[_fam_brush(r["sid"]) for r in pts], hoverable=True,
                tip=lambda x, y, data: (
                    f"{str(UTCDateTime(x))[:19]}  CC {y:.3f}\n"
                    f"{(_run.get('_leaf_lab') or {}).get(data, data)}"))
            sc.sigClicked.connect(_on_res_click)
            res_pw.addItem(sc)
        ref = next((r for r in rows if r["is_ref"] and r["sid"] in ot), None)
        if ref is not None:
            res_pw.addItem(pg.ScatterPlotItem(
                x=[ot[ref["sid"]]], y=[1.0], symbol='star', size=14,
                pen=pg.mkPen(theme.get('FG_TEXT')),
                brush=pg.mkBrush(theme.get('WARNING'))))
        _run["_res_hl"] = None
        n_fam = len(set(_run["fam"].values())) if _run["fam"] else 0
        res_pw.setTitle(f"Max CC vs origin time ({len(pts)} traces"
                        + (f", {n_fam} famil{'y' if n_fam == 1 else 'ies'} "
                           f"at the dendrogram cut)" if n_fam else
                           "; run Matrix to color by family)"))

    def _highlight_res(sid):
        """Ring the clicked row's point on the Results plot."""
        old = _run.get("_res_hl")
        if old is not None:
            res_pw.removeItem(old)
            _run["_res_hl"] = None
        row = next((r for r in _run["rows"] if r["sid"] == sid), None)
        if row is None or sid not in _run["otimes"]:
            return
        hl = pg.ScatterPlotItem(
            x=[_run["otimes"][sid]], y=[row["cc"]], size=16,
            pen=pg.mkPen(theme.get('FG_TEXT'), width=2), brush=pg.mkBrush(None))
        res_pw.addItem(hl)
        _run["_res_hl"] = hl

    def _on_res_click(_item, points, _ev=None):
        if not points:
            return
        sid = points[0].data()
        for r in range(table.rowCount()):
            it = table.item(r, 0)
            if it is not None and it.data(Qt.ItemDataRole.UserRole) == sid:
                table.selectRow(r)
                table.scrollToItem(it)
                _on_row_clicked(r, 0)
                break

    def _refresh_fam_views():
        """Re-color Results plot, Plots scatter, and Matrix strips after
        the dendrogram cut moved."""
        _fill_res_plot()
        _fill_plots()
        _draw_strips()

    # ── Matrix mode ──────────────────────────────────────────────────────
    def _correlate_matrix():
        pool, err = _pool_traces()
        if err:
            stat_lbl.setText(err)
            return
        cw = _cursor_win()
        if cw is None:
            stat_lbl.setText("Correlate: place a dual-line cursor around "
                             "the window first (press 'd').")
            return
        p = _params()
        if p is None:
            return
        f0, f1, maxlag = p
        w0, w1, rel = cw
        _run_setup(pool, w0, w1, rel, f0, f1, maxlag)
        n = len(pool)
        stat_lbl.setText(f"Matrix: {n}×{n} ({n * (n - 1) // 2} pairs)…")
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents()
        # Prepare every template window once
        wins, sids = [], []
        for t in pool:
            a0, a1 = _trace_win(t, w0, w1, rel)
            wins.append((_prep(t, a0, a1, f0, f1), t, a0, a1))
            sids.append(slot_id(t))
        M = np.full((n, n), np.nan)
        np.fill_diagonal(M, 1.0)
        for i in range(n):
            wi = wins[i][0]
            if wi is None:
                continue
            for j in range(i + 1, n):
                tj, a0j, a1j = wins[j][1], wins[j][2], wins[j][3]
                out = _pair_cc(wi, tj, a0j, a1j, f0, f1, maxlag)
                if out is None:
                    continue
                met = _cc_metrics(out[1], wi.stats.sampling_rate, maxlag)
                if met is None:
                    continue
                M[i, j] = M[j, i] = met[0]
            if i % 10 == 0:
                stat_lbl.setText(f"Matrix: row {i + 1}/{n}…")
                QApplication.processEvents()
        _run["mat"] = (M, sids, {slot_id(t): t.id for t in pool})
        if not _run["mags"]:
            _run["mags"] = _trace_mags(pool)
        _run["_leaf_lab"] = _leaf_labels(pool)
        _draw_dendro()
        _draw_matrix()
        _fill_res_plot()
        _fill_plots()
        sortcc_btn.setEnabled(True)    # dendrogram-order sort
        _thr_refresh()                 # Threshold pop-up, if open
        stat_lbl.setText(
            f"Matrix done: {n}×{n} · {f0:g}–{f1:g} Hz · ±{maxlag:g} s "
            f"(median CC {np.nanmedian(M[~np.eye(n, dtype=bool)]):.2f})"
            + _run["_rate_note"])
        tabs.setCurrentIndex(1)

    def _matrix_order(sids):
        mode = ord_box.currentText()
        if mode == "Magnitude":
            mags = _run["mags"]
            return sorted(range(len(sids)),
                          key=lambda i: (mags.get(sids[i]) is None,
                                         -(mags.get(sids[i]) or 0.0)))
        if mode == "Dendrogram" and _run.get("_dendro"):
            return list(_run["_dendro"]["leaves"])
        if mode == "Max CC vs reference" and _run["rows"]:
            cc_by_sid = {r["sid"]: r["cc"] for r in _run["rows"]}
            return sorted(range(len(sids)),
                          key=lambda i: -(cc_by_sid.get(sids[i]) or -2.0))
        return list(range(len(sids)))

    def _draw_matrix():
        if _run["mat"] is None:
            return
        M, sids, labels = _run["mat"]
        order = _matrix_order(sids)
        Mo = M[np.ix_(order, order)]
        disp = np.nan_to_num(Mo, nan=0.0)
        mat_img.setImage(disp.T, levels=(0.0, 1.0), autoLevels=False)
        _run["_order"] = order
        _draw_strips()

    def _draw_strips():
        """Family-color strips along the matrix's left and bottom edges."""
        for it in _run.get("_strips") or []:
            mat_pw.removeItem(it)
        _run["_strips"] = []
        if _run["mat"] is None or not _run["fam"]:
            return
        _M, sids, _lab = _run["mat"]
        order = _matrix_order(sids)
        n = len(order)
        w = max(1.0, 0.025 * n)
        br = [pg.mkBrush(_run["fam"].get(sids[oi], _SINGLE)) for oi in order]
        pos = np.arange(n) + 0.5
        for it in (pg.BarGraphItem(x0=-w, width=w, y=pos, height=1.0,
                                   brushes=br, pen=pg.mkPen(None)),
                   pg.BarGraphItem(x=pos, width=1.0, y0=-w, height=w,
                                   brushes=br, pen=pg.mkPen(None))):
            mat_pw.addItem(it)
            _run["_strips"].append(it)

    ord_box.currentTextChanged.connect(lambda _t: _draw_matrix())

    def _on_mat_hover(pos):
        if _run["mat"] is None:
            return
        M, sids, labels = _run["mat"]
        order = _run.get("_order") or list(range(len(sids)))
        vb = mat_pw.getViewBox()
        p = vb.mapSceneToView(pos)
        i, j = int(p.y()), int(p.x())
        if 0 <= i < len(order) and 0 <= j < len(order):
            oi, oj = order[i], order[j]
            v = M[oi, oj]
            mat_hover.setText(
                f"[{labels[sids[oi]]} × {labels[sids[oj]]}]  CC = "
                + ("n/a" if np.isnan(v) else f"{v:.3f}"))

    mat_pw.scene().sigMouseMoved.connect(_on_mat_hover)

    # ── Dendrogram (clusters the Matrix-mode CC matrix) ──────────────────
    # 20 distinct family colors, largest family first; families beyond
    # 20 share one muted color, singletons are dim gray.
    _FAM_COLORS = ("#4fc3f7", "#ffb74d", "#81c784", "#e57373", "#ba68c8",
                   "#fff176", "#4db6ac", "#f06292", "#a1887f", "#90a4ae",
                   "#1e88e5", "#fb8c00", "#43a047", "#e53935", "#8e24aa",
                   "#fdd835", "#00897b", "#d81b60", "#c0ca33", "#6d4c41")
    _FAM_OVERFLOW = "#9e9e9e"
    _SINGLE = "#4a4a4a"

    def _leaf_labels(pool):
        """sid → 'origin-time  ORID n' leaf label.  ORID comes from wftag
        provenance / session tr._orid / pick associations; prefer an
        origin whose time falls inside the trace span.  Falls back to
        trace start + id when no origin is linked."""
        from ..picks import _get_wftag_map, _get_assoc_map
        db = _st._db[0]
        try:
            _orgs = ({int(o['orid']): o for o in db.get_origins()
                      if o.get('orid') is not None}
                     if db is not None else {})
        except Exception:
            _orgs = {}
        wmap, amap = _get_wftag_map(), _get_assoc_map()
        out = {}
        for t in pool:
            orids = set()
            wfid = getattr(t, '_wfid', None)
            if wfid:
                orids |= {int(o) for o in wmap.get(int(wfid), ())}
            _o = getattr(t, '_orid', None)
            if _o is not None:
                orids.add(int(_o))
            sid = slot_id(t)
            for p in _st._db_picks:
                if p.get('slot_id') == sid and p.get('arid') is not None:
                    orids |= {int(o) for o in amap.get(int(p['arid']), ())}
            ts, te = float(t.stats.starttime), float(t.stats.endtime)
            best = next((o for o in sorted(orids)
                         if o in _orgs
                         and ts <= float(_orgs[o].get('time') or 0) <= te),
                        None)
            if best is None and orids:
                best = min(orids)
            if best is not None and best in _orgs:
                ot = str(UTCDateTime(float(_orgs[best].get('time', 0))))[:16]
                out[sid] = f"{ot}  ORID {best}"
            else:
                out[sid] = f"{str(t.stats.starttime)[:16]}  {t.id}"
        return out

    def _dendro_recolor():
        """Color branches below the cut, the leaf color bar, and the shared
        family map for the current cut position."""
        d = _run.get("_dendro")
        if not d:
            return
        from scipy.cluster.hierarchy import fcluster, dendrogram
        from collections import Counter
        Z, n, sids = d["Z"], d["n"], d["sids"]
        cut = max(0.0, float(dend_cut.value()))
        fam = fcluster(Z, t=cut, criterion='distance')
        sizes = Counter(fam)
        fams = [f for f, c in sizes.most_common() if c >= 2]
        cmap = {f: (_FAM_COLORS[i] if i < len(_FAM_COLORS) else _FAM_OVERFLOW)
                for i, f in enumerate(fams)}
        leaf_col = [cmap.get(fam[i], _SINGLE) for i in range(n)]
        _run["fam"] = {sids[i]: cmap[fam[i]] for i in range(n)
                       if fam[i] in cmap}
        # Family membership at this cut (largest first) for the centre tool
        d["fam_list"] = [(f, cmap[f], [sids[i] for i in range(n) if fam[i] == f])
                         for f in fams]
        d["fam_of"] = {sids[i]: fam[i] for i in range(n)}
        _refresh_fam_box()
        # A merge at or below the cut lies inside one family → its color
        gray = theme.get('FG_DIM')
        lead = d["lead"]

        def _lc(node):
            return (leaf_col[lead[node]] if Z[node - n, 2] <= cut else gray)
        dn = dendrogram(Z, no_plot=True, link_color_func=_lc)
        for it in d["curves"]:
            dend_pw.removeItem(it)
        by = {}
        for ic, dc, c in zip(dn["icoord"], dn["dcoord"], dn["color_list"]):
            xs, ys = by.setdefault(c, ([], []))
            for k in range(3):
                xs += [dc[k], dc[k + 1]]
                ys += [ic[k], ic[k + 1]]
        d["curves"] = []
        for c, (xs, ys) in by.items():
            it = pg.PlotCurveItem(
                x=np.asarray(xs), y=np.asarray(ys), connect='pairs',
                pen=pg.mkPen(c, width=1 if c == gray else 2))
            dend_pw.addItem(it)
            d["curves"].append(it)
        # Rebuild the color bar (setOpts(brushes=) doesn't reliably repaint)
        if d.get("bars") is not None:
            dend_pw.removeItem(d["bars"])
        d["bars"] = pg.BarGraphItem(
            x0=-d["bw"], width=d["bw"] * 0.9,
            y=[5.0 + 10.0 * i for i in range(n)], height=10.0,
            brushes=[pg.mkBrush(leaf_col[oi]) for oi in d["leaves"]],
            pen=pg.mkPen(None))
        dend_pw.addItem(d["bars"])
        n_single = sum(1 for f in fam if sizes[f] == 1)
        n_over = max(0, len(fams) - len(_FAM_COLORS))
        dend_lbl.setText(
            f"Cut at CC ≥ {1.0 - cut:.2f} (d = {cut:.2f})  →  "
            f"{len(fams)} famil{'y' if len(fams) == 1 else 'ies'} of ≥2 "
            f"members, {n_single} singleton(s)"
            + (f"; the {n_over} smallest families share gray"
               if n_over else "")
            + f".  {d['method'].capitalize()} linkage, cophenetic corr "
              f"{d['coph'].get(d['method'], float('nan')):.2f}.  Drag the gold "
              f"line to re-cut.")

    _COLOR_NAMES = {"#4fc3f7": "light blue", "#ffb74d": "orange",
                    "#81c784": "green", "#e57373": "red", "#ba68c8": "purple",
                    "#fff176": "yellow", "#4db6ac": "teal", "#f06292": "pink",
                    "#a1887f": "brown", "#90a4ae": "blue-gray",
                    "#1e88e5": "blue", "#fb8c00": "dark orange",
                    "#43a047": "dark green", "#e53935": "dark red",
                    "#8e24aa": "violet", "#fdd835": "gold", "#00897b": "dark teal",
                    "#d81b60": "magenta", "#c0ca33": "lime", "#6d4c41": "dark brown",
                    _FAM_OVERFLOW: "gray"}

    def _sel_family():
        """(rank, label, color, member sids) of the chosen family at the
        current cut — the family containing the anchor trace (clicked leaf
        / combo), else the largest.  None if there are no families."""
        d = _run.get("_dendro")
        if not d or not d.get("fam_list"):
            return None
        anchor = _run.get("_fam_anchor")
        lab = d["fam_of"].get(anchor) if anchor is not None else None
        for k, (f, c, mem) in enumerate(d["fam_list"]):
            if f == lab:
                return k, f, c, mem
        f, c, mem = d["fam_list"][0]
        return 0, f, c, mem

    def _fam_text(k, c, mem):
        return (f"Family {k + 1} ({_COLOR_NAMES.get(c, c)}, "
                f"{len(mem)} traces)")

    def _refresh_fam_box():
        d = _run.get("_dendro")
        fam_box.blockSignals(True)
        fam_box.clear()
        if not d or not d.get("fam_list"):
            fam_box.addItem("(no families at this cut)", None)
            fam_btn.setEnabled(False)
        else:
            fam_box.addItem("Largest", None)
            for k, (f, c, mem) in enumerate(d["fam_list"]):
                fam_box.addItem(_fam_text(k, c, mem), mem[0])
            sel = _sel_family()
            anchor = _run.get("_fam_anchor")
            if anchor is not None and sel is not None and anchor in sel[3]:
                fam_box.setCurrentIndex(sel[0] + 1)
            else:
                fam_box.setCurrentIndex(0)
            fam_btn.setEnabled(True)
        fam_box.blockSignals(False)
        _draw_fam_outline()

    def _draw_fam_outline():
        """White box around the chosen family's leaves (contiguous in the
        tree) from the color bar to the cut line."""
        d = _run.get("_dendro")
        if not d:
            return
        if d.get("outline") is not None:
            dend_pw.removeItem(d["outline"])
            d["outline"] = None
        sel = _sel_family()
        if sel is None:
            return
        pos = {d["sids"][oi]: i for i, oi in enumerate(d["leaves"])}
        ys = [5.0 + 10.0 * pos[s] for s in sel[3] if s in pos]
        y0, y1 = min(ys) - 5.0, max(ys) + 5.0
        x0, x1 = -d["bw"], max(0.0, float(dend_cut.value()))
        d["outline"] = pg.PlotCurveItem(
            x=[x0, x1, x1, x0, x0], y=[y0, y0, y1, y1, y0],
            pen=pg.mkPen(theme.get('FG_TEXT'), width=2))
        dend_pw.addItem(d["outline"])

    def _on_fam_box(_i):
        _run["_fam_anchor"] = fam_box.currentData()   # None = Largest
        _draw_fam_outline()

    fam_box.currentIndexChanged.connect(_on_fam_box)

    def _on_dend_click(ev):
        d = _run.get("_dendro")
        if not d or ev.button() != Qt.MouseButton.LeftButton:
            return
        vb = dend_pw.getViewBox()
        if not vb.sceneBoundingRect().contains(ev.scenePos()):
            return
        p = vb.mapSceneToView(ev.scenePos())
        i = int(p.y() // 10.0)
        if not 0 <= i < d["n"]:
            return
        sid = d["sids"][d["leaves"][i]]
        if sid not in _run["fam"]:
            set_status(f"{(_run.get('_leaf_lab') or {}).get(sid, sid)} is a "
                       f"singleton at this cut — no family to choose.")
            return
        _run["_fam_anchor"] = sid
        _refresh_fam_box()
        sel = _sel_family()
        if sel is not None:
            set_status(f"Chose {_fam_text(sel[0], sel[2], sel[3])} — "
                       f"'Use family centre as reference' picks its medoid.")

    dend_pw.scene().sigMouseClicked.connect(_on_dend_click)

    def _use_family_centre():
        sel = _sel_family()
        if sel is None or _run["mat"] is None:
            set_status("Family centre: run Matrix first (needs ≥2-member "
                       "families at the cut).")
            return
        k, _f, c, mem = sel
        M, sids, _lab = _run["mat"]
        idx = {s: i for i, s in enumerate(sids)}
        ii = [idx[s] for s in mem if s in idx]
        sub = M[np.ix_(ii, ii)].astype(float)
        np.fill_diagonal(sub, np.nan)
        with np.errstate(all='ignore'):
            mean_cc = np.nanmean(sub, axis=1)
        j = int(np.nanargmax(mean_cc))
        sid = sids[ii[j]]
        r = ref_box.findData(sid)
        if r < 0:
            set_status("Family centre is not in the current Reference list "
                       "(Station changed since the Matrix run?) — re-run "
                       "Matrix.")
            return
        ref_box.setCurrentIndex(r)
        try:
            from ..plot.canvas import set_trace_selection
            set_trace_selection({sid})
        except Exception as e:
            if _DEBUG:
                print(f"  [CORR] lane select swallowed: {e}")
        d = _run["_dendro"]
        if d.get("centre") is not None:
            dend_pw.removeItem(d["centre"])
        pos = {d["sids"][oi]: i for i, oi in enumerate(d["leaves"])}
        d["centre"] = pg.ScatterPlotItem(
            x=[-d["bw"] / 2.0], y=[5.0 + 10.0 * pos[sid]], symbol='star',
            size=16, pen=pg.mkPen(theme.get('BG_PANEL')),
            brush=pg.mkBrush(theme.get('WARNING')))
        dend_pw.addItem(d["centre"])
        lab = (_run.get('_leaf_lab') or {}).get(sid, str(sid))
        msg = (f"Reference ← {lab} — centre of {_fam_text(k, c, mem)}, mean CC "
               f"{mean_cc[j]:.2f} to the other members.  Press Correlate.")
        set_status(msg)
        dend_hover.setText(msg)
        if _DEBUG:
            print(f"  [CORR] family centre: {lab} mean CC {mean_cc[j]:.3f} "
                  f"(n={len(ii)})")

    fam_btn.clicked.connect(_use_family_centre)

    def _dendro_ticks():
        """Leaf labels thinned to what fits the visible range (~20 px)."""
        d = _run.get("_dendro")
        if not d:
            return
        vb = dend_pw.getViewBox()
        y0, y1 = vb.viewRange()[1]
        px_per_leaf = max(1e-6, vb.height()) / max(1e-6, (y1 - y0) / 10.0)
        step = max(1, int(np.ceil(20.0 / px_per_leaf)))
        lab = _run.get("_leaf_lab") or {}
        ticks = []
        for i, oi in enumerate(d["leaves"]):
            y = 5.0 + 10.0 * i
            if i % step == 0 and y0 - 10.0 <= y <= y1 + 10.0:
                ticks.append((y, lab.get(d["sids"][oi], str(d["sids"][oi]))))
        ax = dend_pw.getAxis('left')
        # pyqtgraph silently drops any label that doesn't fit inside the
        # axis box — size the axis to the widest label in view
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(ax.style.get('tickFont') or dend_pw.font())
        w = max((fm.horizontalAdvance(t) for _y, t in ticks), default=40)
        ax.setWidth(int(w * 1.15) + 20)
        ax.setTicks([ticks])

    def _dendro_fit():
        d = _run.get("_dendro")
        if not d:
            return
        dend_pw.setXRange(-d["bw"], d["maxd"] * 1.05, padding=0)
        dend_pw.setYRange(0.0, 10.0 * d["n"], padding=0.01)

    def _on_dend_hover(pos):
        d = _run.get("_dendro")
        if not d:
            return
        p = dend_pw.getViewBox().mapSceneToView(pos)
        i = int(p.y() // 10.0)
        if 0 <= i < d["n"]:
            sid = d["sids"][d["leaves"][i]]
            c = _run["fam"].get(sid)
            fam_txt = "singleton"
            if c:
                n_in = sum(1 for v in _run["fam"].values() if v == c)
                fam_txt = f"family of {n_in}" + (
                    " (shared gray)" if c == _FAM_OVERFLOW else "")
            dend_hover.setText(
                f"{(_run.get('_leaf_lab') or {}).get(sid, sid)}  ·  {fam_txt}")

    def _draw_dendro():
        if _run["mat"] is None:
            return
        M, sids, _ = _run["mat"]
        n = len(sids)
        dend_pw.clear()
        if n < 3:
            dend_lbl.setText("Dendrogram needs a matrix of 3+ traces.")
            _run["_dendro"] = None
            _run["fam"] = {}
            return
        from scipy.cluster.hierarchy import linkage, dendrogram
        from scipy.spatial.distance import squareform
        # 1 − CC distance; failed pairs (NaN) → 2.0 (worse than any real)
        D = 1.0 - np.where(np.isnan(M), -1.0, M)
        D = np.clip((D + D.T) / 2.0, 0.0, None)
        np.fill_diagonal(D, 0.0)
        from scipy.cluster.hierarchy import cophenet
        cond = squareform(D, checks=False)
        method = _LINKS[max(0, link_box.currentIndex())]
        # Cophenetic correlation of every method — how faithfully each tree
        # keeps the real 1 − CC distances (shown in Threshold…)
        coph = {}
        for _m in _LINKS:
            try:
                coph[_m] = float(cophenet(linkage(cond, method=_m), cond)[0])
            except Exception:
                coph[_m] = float('nan')
        Z = linkage(cond, method=method)
        leaves = dendrogram(Z, no_plot=True)["leaves"]   # bottom → top
        # lead[node] = one leaf under each tree node (n + k = merge k)
        lead = list(range(n)) + [0] * (n - 1)
        for k in range(n - 1):
            lead[n + k] = lead[int(Z[k, 0])]
        maxd = float(Z[:, 2].max()) if len(Z) else 1.0
        bw = 0.04 * maxd
        # Leaf color bar left of the tree (x < 0) — built by _dendro_recolor
        if float(dend_cut.value()) > maxd:
            dend_cut.setValue(min(0.3, maxd))
        dend_pw.addItem(dend_cut)
        dend_pw.getViewBox().setLimits(
            xMin=-bw * 1.5, xMax=maxd * 1.2, yMin=-10.0, yMax=10.0 * n + 10.0)
        _run["_dendro"] = {"Z": Z, "leaves": leaves, "lead": lead, "n": n,
                           "sids": sids, "bars": None, "curves": [],
                           "maxd": maxd, "bw": bw, "outline": None,
                           "centre": None, "method": method, "coph": coph}
        _dendro_fit()
        _dendro_recolor()
        _dendro_ticks()

    # Tree recolors live while dragging; the other tabs on release
    dend_cut.sigPositionChanged.connect(lambda _l: _dendro_recolor())
    dend_cut.sigPositionChangeFinished.connect(
        lambda _l: _refresh_fam_views())

    def _on_linkage(_i):
        """Re-cluster the current Matrix with the chosen linkage."""
        if _run["mat"] is None:
            return
        _draw_dendro()
        _draw_matrix()
        _refresh_fam_views()
        _thr_refresh()

    link_box.currentIndexChanged.connect(_on_linkage)

    # ── Threshold pop-up: families / clusters vs. cut height ─────────────
    # x = cut height (cophenetic distance, 1 − CC); y = number of clusters.
    # The curve drops fast while families merge internally and flattens
    # once unrelated groups start merging — drag the line to that knee.
    # Its line and the dendrogram's gold cut line move together.
    _thr = {"dlg": None}

    def _thr_curves():
        d = _run.get("_dendro")
        if not d:
            return None
        from scipy.cluster.hierarchy import fcluster
        from collections import Counter
        Z, n = d["Z"], d["n"]
        hts = np.unique(np.concatenate(([0.0], Z[:, 2], [d["maxd"] * 1.05])))
        xs, n_cl, n_fam, frac = [], [], [], []
        for h in hts:
            lab = fcluster(Z, t=float(h), criterion='distance')
            sizes = Counter(lab)
            xs.append(float(h))
            n_cl.append(len(sizes))
            n_fam.append(sum(1 for c in sizes.values() if c >= 2))
            frac.append(sum(c for c in sizes.values() if c >= 2) / n)
        return np.array(xs), np.array(n_cl), np.array(n_fam), np.array(frac)

    def _step(x, y, x_end):
        """Step-function coordinates: value y[i] holds from x[i] to x[i+1]."""
        xx = np.repeat(np.append(x, x_end), 2)[1:-1]
        return xx, np.repeat(y, 2)

    def _thr_readout():
        dlg = _thr["dlg"]
        cur = _thr.get("curves")
        if dlg is None or cur is None:
            return
        x = float(dend_cut.value())
        i = max(0, int(np.searchsorted(cur[0], x, side='right')) - 1)
        _thr["lbl"].setText(
            f"Cut d = {x:.3f}  (CC ≥ {1.0 - x:.2f}):  {cur[2][i]} families of ≥2, "
            f"{cur[1][i] - cur[2][i]} singletons, {100 * cur[3][i]:.0f}% of "
            f"traces in a family\nGray = all clusters (incl. singletons) · "
            f"blue = families (≥2) · drag the line to the knee")

    def _thr_refresh():
        dlg = _thr["dlg"]
        if dlg is None:
            return
        d = _run.get("_dendro")
        pw = _thr["pw"]
        pw.clear()
        cur = _thr_curves()
        _thr["curves"] = cur
        if cur is None:
            _thr["lbl"].setText("Run Matrix first.")
            return
        xs, n_cl, n_fam, _frac = cur
        x_end = d["maxd"] * 1.05
        pw.plot(*_step(xs, n_cl, x_end), pen=pg.mkPen(theme.get('FG_DIM'),
                width=1.5))
        pw.plot(*_step(xs, n_fam, x_end), pen=pg.mkPen(theme.get('ACCENT'),
                width=2.5))
        pw.addItem(_thr["line"])
        _thr["line"].setBounds((0.0, x_end))
        _thr["line"].blockSignals(True)
        _thr["line"].setValue(float(dend_cut.value()))
        _thr["line"].blockSignals(False)
        pw.setXRange(0.0, x_end, padding=0.02)
        coph = d.get("coph", {})
        pw.setTitle("Cophenetic correlation: " + " · ".join(
            f"{'▶ ' if m == d['method'] else ''}{m} {coph.get(m, float('nan')):.2f}"
            for m in _LINKS))
        pw.setToolTip("Gray: all clusters (incl. singletons).  Blue: families\n"
                      "(≥2 members).  Cophenetic correlation — higher means the\n"
                      "tree keeps the real 1 − CC distances better; ▶ = current\n"
                      "linkage.  Drag the line to the knee of the gray curve.")
        _thr_readout()

    def _open_threshold():
        if _run.get("_dendro") is None:
            set_status("Threshold: run Matrix first.")
            return
        if _thr["dlg"] is not None:
            _thr["dlg"].raise_()
            _thr["dlg"].activateWindow()
            _thr_refresh()
            return
        td = QDialog(dlg)
        td.setWindowTitle("Correlate — Dendrogram threshold")
        td.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
        tl = QVBoxLayout(td)
        lbl = _lbl("")
        tl.addWidget(lbl)
        pw = pg.PlotWidget()
        pw.setBackground(theme.get('BG_PANEL'))
        pw.setLabel('bottom', 'Cut height — cophenetic distance (1 − CC)')
        pw.setLabel('left', 'Number of clusters')
        pw.getAxis('bottom').enableAutoSIPrefix(False)
        pw.showGrid(x=True, y=True, alpha=0.2)
        tl.addWidget(pw, stretch=1)
        line = pg.InfiniteLine(
            pos=float(dend_cut.value()), angle=90, movable=True,
            pen=pg.mkPen(theme.get('WARNING'), width=2),
            hoverPen=pg.mkPen(theme.get('WARNING'), width=4))

        def _line_moved(_l):
            x = float(line.value())
            if abs(float(dend_cut.value()) - x) > 1e-9:
                dend_cut.setValue(x)          # tree recolors live
            _thr_readout()

        line.sigPositionChanged.connect(_line_moved)
        line.sigPositionChangeFinished.connect(lambda _l: _refresh_fam_views())
        _thr.update(dlg=td, pw=pw, line=line, lbl=lbl)

        def _closed(_r=0):
            _thr["dlg"] = None
        td.finished.connect(_closed)
        td.resize(760, 420)
        td.show()
        _thr_refresh()

    def _cut_to_thr(_l):
        line = _thr.get("line")
        if _thr["dlg"] is not None and line is not None:
            x = float(dend_cut.value())
            if abs(float(line.value()) - x) > 1e-9:
                line.blockSignals(True)
                line.setValue(x)
                line.blockSignals(False)
            _thr_readout()

    dend_cut.sigPositionChanged.connect(_cut_to_thr)
    thr_btn.clicked.connect(_open_threshold)
    dend_pw.getViewBox().sigYRangeChanged.connect(lambda *_a: _dendro_ticks())
    dend_pw.getViewBox().sigResized.connect(lambda *_a: _dendro_ticks())
    dend_pw.scene().sigMouseMoved.connect(_on_dend_hover)
    dend_fit.clicked.connect(_dendro_fit)

    # ── Align by Lag ─────────────────────────────────────────────────────
    def _align_by_lag():
        rows = [r for r in _run["rows"] if not r["is_ref"]]
        if not rows:
            stat_lbl.setText("Run reference-mode Correlate first.")
            return
        if _st.state.get("_align_mode") != "relative":
            stat_lbl.setText("Align by Lag needs relative / pick alignment "
                             "(View → Align Relative or Align on Pick).")
            return
        n = 0
        for r in rows:
            t = r["trace"]
            t._time_shift = getattr(t, '_time_shift',
                                    float(t.stats.starttime)) + r["lag"]
            n += 1
        from ..plot import canvas as _cv
        _st.state["cache"] = {}
        _cv.build_figure()
        _cv.redraw()
        _cv._refresh_picks()
        lags = np.array([r["lag"] for r in rows])
        set_status(f"Align by Lag: {n} traces shifted "
                   f"(median |lag| {np.median(np.abs(lags)):.3f} s) — "
                   "undo via View → Align on Pick / Relative.")
        stat_lbl.setText(f"Aligned {n} traces by their measured lags — "
                         "re-correlate to verify (lags should collapse to ~0).")

    align_btn.clicked.connect(_align_by_lag)

    # ── Sort viewer by CC ────────────────────────────────────────────────
    def _sort_by_dendro():
        """Lanes in dendrogram order (tree top → viewer top), colored by
        family at the current cut; traces outside the matrix follow below
        in their current order with their normal colors."""
        d = _run.get("_dendro")
        if not d:
            set_status("Sort: run Matrix first — the Matrix / Dendrogram "
                       "sort uses its tree.")
            return
        order = [d["sids"][oi] for oi in reversed(d["leaves"])]
        rank = {sid: i for i, sid in enumerate(order)}
        unique = _st.state["unique_traces"]
        unique[:] = sorted(unique, key=lambda tr: rank.get(slot_id(tr),
                                                           len(rank)))
        fam = _run.get("fam") or {}
        colors = {sid: fam.get(sid, "#7a7a7a") for sid in order}
        from ..plot import canvas as _cv
        _cv.set_lane_color_override(colors)
        _st.state["scroll_pos"] = 0
        _cv.build_figure()
        _cv.redraw()
        _cv._refresh_picks()
        n_fam = len(set(fam.values()))
        set_status(f"Sorted viewer in dendrogram order — {len(order)} lanes, "
                   f"{n_fam} famil{'y' if n_fam == 1 else 'ies'} colored at "
                   f"CC ≥ {1.0 - float(dend_cut.value()):.2f} (singletons gray).  "
                   f"View ▸ Color restores the normal colors.")

    def _sort_by_cc():
        if tabs.currentIndex() in (1, 2):      # Matrix / Dendrogram tab
            _sort_by_dendro()
            return
        cc_map = {r["sid"]: r["cc"] for r in _run["rows"]}
        if not cc_map:
            set_status("Sort: run Correlate first (Results tab sorts by CC "
                       "vs the reference).")
            return
        unique = _st.state["unique_traces"]
        unique[:] = sorted(
            unique, key=lambda tr: (cc_map.get(slot_id(tr)) is None,
                                    -(cc_map.get(slot_id(tr)) or 0.0)))
        from ..plot import canvas as _cv
        _st.state["scroll_pos"] = 0
        _cv.build_figure()
        _cv.redraw()
        _cv._refresh_picks()
        set_status("Sorted viewer by max CC (most similar first).")

    sortcc_btn.clicked.connect(_sort_by_cc)

    # ── Export ───────────────────────────────────────────────────────────
    def _export():
        if not _run["rows"]:
            return
        path, _f = QFileDialog.getSaveFileName(
            dlg, "Export correlation results", "correlation_results.txt",
            "Text files (*.txt)")
        if not path:
            return
        w0, w1, rel = _run["win"]
        p = _params() or (0, 0, 0)
        with open(path, 'w') as f:
            f.write(f"# GWV correlation results\n"
                    f"# window: {w0} {w1} ({'relative s' if rel else 'epoch'})"
                    f" · band {p[0]}-{p[1]} Hz · maxlag {p[2]} s\n"
                    f"# trace\tstart\tcc\tlag_s\tz\trel_amp\tdelta_m\tmag\n")
            for r in _run["rows"]:
                t = r["trace"]
                amp, mag, z = r["amp"], r["mag"], r["z"]
                dm = ("" if amp is None or amp <= 0
                      else f"{np.log10(amp):.3f}")
                z_s = "" if r["is_ref"] else f"{z:.1f}"
                a_s = "" if amp is None else f"{amp:.4f}"
                m_s = "" if mag is None else f"{mag:.2f}"
                f.write(f"{t.id}\t{t.stats.starttime}\t{r['cc']:.4f}\t"
                        f"{r['lag']:.4f}\t{z_s}\t{a_s}\t{dm}\t{m_s}\n")
        stat_lbl.setText(f"Exported {len(_run['rows'])} rows → {path}")

    export_btn.clicked.connect(_export)

    ref_btn.clicked.connect(_correlate_ref)
    mat_btn.clicked.connect(_correlate_matrix)

    if err0:
        stat_lbl.setText(err0)

    dlg.show()
    return dlg
