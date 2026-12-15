# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/psd_dialog.py — Welch PSD (Power Spectral Density) dialog with SAC2PSD-style
percentile statistics.

Non-blocking dialog: select a noise chunk, remove instrument response,
and display a Welch PSD with selectable noise model reference curves.
Multiple windows can be open simultaneously.

Two stacked, independent subplots — top: seismic (dB re 1 nm²/Hz), bottom:
infrasound (dB re 1 Pa²/Hz) — so one figure can show both phenomenologies.
Each panel has its own Show toggle, Lock/Clear buttons, and noise models.
Lock stacks: locking again pushes the previous snapshot into an archive
(palette-colored) so results pile up until Clear removes them all.
  Seismic panel    → Peterson NLNM/NHNM
  Infrasound panel → Bowman 2005, Marty 2019, Microbarom Band, Raspet stub
"""
import math
import threading

import numpy as np
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..constants import (
    _PSD_OUT_KEYS, _PSD_OUT_LABELS,
    _SEISMIC_NOISE_MODELS, _INFRASOUND_NOISE_MODELS,
    DEBUG as _DEBUG,
)
from ..dsp import (
    _compute_psd_data, _peterson_curves,
    _is_infrasound_channel, _bowman_curves, _idc_infra_curves,
    _marty_curves, _wenz_curves,
    _raspet_stub,
)
from ..signals import _sigs_ref, connect_until_closed


def psd_dialog():
    """
    Non-blocking dialog: select a noise chunk, remove instrument response,
    and display a Welch PSD with selectable noise model reference curves.
    Multiple windows can be open simultaneously.
    """
    if not _st.state["unique_traces"]:
        from ..plot.canvas import set_status; set_status("Load data before opening PSD dialog.")
        return

    _st._psd_dlg_counter[0] += 1
    dlg_id = _st._psd_dlg_counter[0]

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — PSD")
    from ..plot.export import install_capture
    install_capture(dlg, "psd")
    dlg.resize(820, 780)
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

    def _entry(default, w=160):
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
            f"selection-background-color:{theme.get('ACCENT')}; }}"
        )
        return c

    # ── Channel row ───────────────────────────────────────────────────────────
    ch_w = QWidget(); ch_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    ch_l = QHBoxLayout(ch_w); ch_l.setContentsMargins(0,0,0,0); ch_l.setSpacing(8)
    ch_l.addWidget(_lbl("Channel:"))
    # One entry per unique NET.STA.LOC.CHAN (load order preserved) — with
    # hundreds of cut noise segments the old per-trace list was unnavigable.
    # Which trace(s) actually feed the PSD is decided at compute time by the
    # Scope, the Start/End window, and the viewer lane selection.
    def _build_trace_labels():
        labels = []
        for tr in _st.state["unique_traces"]:
            if tr.id not in labels:
                labels.append(tr.id)
        return labels

    _trace_ids = _build_trace_labels()
    ch_box = _combo(_trace_ids if _trace_ids else ["(no data)"])
    ch_box.setToolTip(
        "Fallback channel when NOTHING is selected in the viewer: every\n"
        "loaded trace with this NET.STA.LOC.CHAN is pooled (epochs, cut\n"
        "noise segments), trimmed to the Start/End window.\n"
        "When viewer lanes ARE selected, the selection drives the PSD and\n"
        "this dropdown is disabled — the readout to the right always\n"
        "states exactly what will be computed.")
    if _st._sgram_sta[0]:
        for i, tid in enumerate(_trace_ids):
            if _st._sgram_sta[0] in tid:
                ch_box.setCurrentIndex(i); break
    ch_l.addWidget(ch_box)
    # Array offer: appears only when the resolved station belongs to a
    # multi-element REFSTA group (site table, epoch-aware) — opt-in.
    arr_cb = QCheckBox("Pool whole array")
    arr_cb.setFont(QFont("Arial", 11))
    arr_cb.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    arr_cb.setToolTip(
        "The resolved station is an element of a multi-element array\n"
        "(site-table REFSTA group).  Checked: pool EVERY loaded element\n"
        "of the array (same NET/CHAN, all epochs).  Unchecked: use only\n"
        "the selected/dropdown traces — deselect noisy elements in the\n"
        "viewer to leave them out.")
    arr_cb.setVisible(False)
    ch_l.addWidget(arr_cb)
    # Live resolution readout: what Compute PSD will act on, updated as
    # the selection / dropdown / array checkbox / time window change.
    readout_lbl = _lbl("")
    readout_lbl.setToolTip(
        "What Compute PSD will act on right now — resolved from the\n"
        "viewer selection (if any), otherwise the Channel dropdown,\n"
        "plus the array checkbox and the Start/End window.")
    ch_l.addWidget(readout_lbl)
    # Output combo lives in the noise-model row (row 2) after Display.
    out_box = _combo(_PSD_OUT_LABELS)
    cur_out = _st.state.get("resp_output", "VEL")
    if cur_out in _PSD_OUT_KEYS:
        out_box.setCurrentIndex(_PSD_OUT_KEYS.index(cur_out))
    out_box.setToolTip(
        "Physical quantity of the data — sets the PSD units and which\n"
        "noise models are comparable.  With 'Remove response' checked the\n"
        "response is deconvolved to this quantity; unchecked, the samples\n"
        "are taken AS-IS in these SI units (use this for pre-corrected\n"
        "data, e.g. SAC files of displacement).  'Counts (raw)' = no\n"
        "unit conversion, dB re 1 count²/Hz.\n"
        "Quantities that make no unit sense for the selected channel\n"
        "type are disabled (Pressure needs a pressure sensor; VEL/DISP/\n"
        "ACC need a seismic sensor).")
    resp_cb = QCheckBox("Remove response")
    resp_cb.setChecked(True)
    resp_cb.setFont(QFont("Arial", 11))
    resp_cb.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    resp_cb.setToolTip(
        "Deconvolve the instrument response inside this dialog (viewer is\n"
        "untouched).  Ignored when the viewer has already removed it.\n"
        "Unchecked = samples are passed through AS-IS, interpreted as the\n"
        "Output quantity in SI units (whether the data is truly corrected\n"
        "is the user's responsibility).")
    log_cb = QCheckBox("Log freq")
    log_cb.setChecked(True)
    log_cb.setFont(QFont("Arial", 11))
    log_cb.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    log_cb.setToolTip("Logarithmic frequency axis; uncheck for linear.")
    ch_l.addStretch()
    # CDF percentile-band legend (top-right of the dialog): one gray chip
    # (same gray as the map inset), each range in its band's fill color.
    # Shown only while percentile bands are on screen in either panel.
    pct_legend_lbl = QLabel(
        "<span style='background-color:#dbdbdb;'>"
        "<b>&nbsp;<span style='color:#99c7ec;'>5\u201395%</span>"
        "&nbsp;<span style='color:#fffad2;'>20\u201380%</span>"
        "&nbsp;<span style='color:#f5a275;'>40\u201360%</span>&nbsp;</b>"
        "</span>")
    pct_legend_lbl.setFont(QFont("Arial", 12))
    pct_legend_lbl.setToolTip("CDF percentile bands (SAC2PSD colors)")
    pct_legend_lbl.setVisible(False)
    ch_l.addWidget(pct_legend_lbl)
    # Batch-PSD magnitude provenance (top-right): how many of the ORIDs
    # matched to the batch traces actually have an mb in the origin table —
    # the primary source of the blue→red coloring.
    mb_count_lbl = _lbl("")
    mb_count_lbl.setToolTip(
        "Magnitude source for the batch coloring.  Each trace is matched\n"
        "to a loaded origin by time span; candidates are pooled per ORID\n"
        "(origin-table mb/ms/ml + netmag rows by magtype) and the single\n"
        "most prevalent magtype colors ALL curves (ties prefer mb, ms,\n"
        "ml).  ORIDs without that type are gray — never a mixed-type\n"
        "color scale.")
    mb_count_lbl.setVisible(False)
    ch_l.addWidget(mb_count_lbl)
    outer.addWidget(ch_w)

    # ── Noise model row ───────────────────────────────────────────────────────
    nm_w = QWidget(); nm_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    nm_l = QHBoxLayout(nm_w); nm_l.setContentsMargins(0,0,0,0); nm_l.setSpacing(8)
    # Seismic/infrasound model combos + labels are placed in their panel's
    # limit rows (created here so they exist before those rows are built).
    seis_model_lbl = _lbl("Seismic model:")
    seis_noise_box = _combo(_SEISMIC_NOISE_MODELS)
    seis_noise_box.setToolTip(
        "Reference curves overlaid on the seismic panel (dashed):\n"
        "Peterson (1993) NLNM/NHNM.")
    if "Peterson NLNM/NHNM" in _SEISMIC_NOISE_MODELS:
        seis_noise_box.setCurrentIndex(
            _SEISMIC_NOISE_MODELS.index("Peterson NLNM/NHNM"))
    infra_model_lbl = _lbl("Infrasound model:")
    infra_noise_box = _combo(_INFRASOUND_NOISE_MODELS)
    if "IDC (Brown et al.)" in _INFRASOUND_NOISE_MODELS:
        infra_noise_box.setCurrentIndex(
            _INFRASOUND_NOISE_MODELS.index("IDC (Brown et al.)"))
    infra_noise_box.setToolTip(
        "Reference curves overlaid on the infrasound panel (dashed):\n"
        "IDC global low/high noise (Brown et al., via ObsPy), Bowman (2005),\n"
        "Marty (2019), microbarom band markers.")
    nm_l.addWidget(_lbl("Display:"))
    disp_box = _combo(["PSD", "Mean ± 1σ", "CDF bands"])
    disp_box.setToolTip(
        "How to display the segment statistics (SAC2PSD style):\n"
        "PSD — Welch mean curve only (linear-power mean, dB display).\n"
        "Mean ± 1σ — dB-space mean with dashed ±1 std-dev flanks,\n"
        "consistent with the CDF percentile bands.\n"
        "CDF bands — median with empirical 5–95 / 20–80 / 40–60 %\n"
        "percentile bands computed across the Welch segments.\n\n"
        "Applies to the live curve of the selected channel's panel only\n"
        "(seismic or infrasound) — the other panel and any locked curves\n"
        "keep the modes they were computed/locked in (Lock freezes what\n"
        "is on screen).")
    nm_l.addWidget(disp_box)
    nm_l.addWidget(_lbl("Output:"))
    nm_l.addWidget(out_box)
    nm_l.addWidget(resp_cb)
    nm_l.addWidget(log_cb)
    nm_l.addStretch()
    outer.addWidget(nm_w)

    # ── Time window row ───────────────────────────────────────────────────────
    tw_w = QWidget(); tw_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    tw_l = QHBoxLayout(tw_w); tw_l.setContentsMargins(0,0,0,0); tw_l.setSpacing(8)
    tw_l.addWidget(_lbl("Start (UTC):"))
    pw = _st.state.get("canvas")
    _vr = pw.viewRange()[0] if pw else [0, 0]
    t0_str = str(UTCDateTime(_vr[0]))[:19] if _vr[0] else ""
    t1_str = str(UTCDateTime(_vr[1]))[:19] if _vr[1] else ""
    t0_entry = _entry(t0_str)
    t1_entry = _entry(t1_str)
    # Deleting the dual cursor clears these (falls back to full extent) —
    # unless the user typed a window by hand (see plot/cursors.py).
    t0_entry.setProperty("clear_on_cursor_delete", True)
    t1_entry.setProperty("clear_on_cursor_delete", True)
    tw_l.addWidget(t0_entry)
    tw_l.addWidget(_lbl("End (UTC):"))
    tw_l.addWidget(t1_entry)

    use_view_btn = QPushButton("Use View")
    use_view_btn.setFont(mono)
    use_view_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:3px 10px;")
    def _use_view():
        if _st.state.get("canvas"):
            _vr2 = _st.state["canvas"].viewRange()[0]
            if _st.state.get("_align_mode") == "relative":
                # Relative (t=0) alignment: the view is seconds from each
                # trace's start — window entries hold plain offsets.
                t0_entry.setText(f"{_vr2[0]:.2f}")
                t1_entry.setText(f"{_vr2[1]:.2f}")
            else:
                t0_entry.setText(str(UTCDateTime(_vr2[0]))[:19])
                t1_entry.setText(str(UTCDateTime(_vr2[1]))[:19])
    use_view_btn.clicked.connect(_use_view)

    def _parse_win():
        """Parse the Start/End entries.  Returns (win0, win1, rel):
        rel=True → offsets in seconds from EACH trace's own starttime
        (relative t=0 alignment — one window brackets every event's
        signal at once); rel=False → absolute epoch seconds.  Blank or
        unparseable entries give (None, None, rel) = full extent."""
        rel = _st.state.get("_align_mode") == "relative"
        a = t0_entry.text().strip()
        b = t1_entry.text().strip()
        if not (a and b):
            return None, None, rel
        def _p(txt):
            try:
                return float(txt)          # plain seconds (relative mode)
            except ValueError:
                return float(UTCDateTime(txt))
        try:
            w0, w1 = _p(a), _p(b)
        except Exception:
            return None, None, rel
        # Absolute UTC strings typed while in relative alignment: honor
        # them as absolute (epochs are huge; offsets are small).
        if rel and w0 > 1e6:
            rel = False
        return w0, w1, rel

    def _trace_win(t, w0, w1, rel):
        """Per-trace absolute window from the parsed entries."""
        if rel:
            ts = float(t.stats.starttime)
            return ts + w0, ts + w1
        return w0, w1

    for _e in (t0_entry, t1_entry):
        _e.setToolTip(
            "Time window (synced with the 'd' dual cursor, or type your\n"
            "own).  Absolute alignment: UTC.  Relative (t=0) alignment:\n"
            "seconds from each trace's start — the same offset window is\n"
            "applied to EVERY trace in the pool.")
    use_view_btn.setToolTip("Set the time window to the currently visible canvas extent.")
    tw_l.addWidget(use_view_btn)
    compute_btn = QPushButton("Compute PSD")
    compute_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    compute_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for('ACCENT')}; border:none; padding:4px 14px;")
    compute_btn.setToolTip(
        "Welch power spectral density of the selected window,\n"
        "plotted in dB with the chosen noise-model overlays.")
    tw_l.addWidget(compute_btn)
    batch_btn = QPushButton("Batch PSD")
    batch_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    batch_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 14px;")
    batch_btn.setToolTip(
        "One PSD PER TRACE in the pool (instead of pooling them into one\n"
        "curve), each auto-locked onto the plot — e.g. 198 events of the\n"
        "same station stacked in one shot.  Curves are colored by event\n"
        "magnitude (blue = smallest → red = largest; gray = no origin\n"
        "matched inside the trace's time span).\n"
        "In relative (t=0) alignment the Start/End window is offsets from\n"
        "each trace's start — set the dual cursor once around the aligned\n"
        "signals and every event is windowed identically.\n"
        "Tip: compute + Lock a noise PSD first; the batch stacks on top.")
    tw_l.addWidget(batch_btn)
    tw_l.addStretch()
    outer.addWidget(tw_w)

    # Lock/Clear buttons are created here and re-parented into the seismic/
    # infrasound limit rows below (insertWidget re-parents them there).
    def _btn(text, tip):
        b = QPushButton(text)
        b.setFont(mono)
        b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 10px;")
        b.setToolTip(tip)
        return b

    lock_seis_btn = _btn(
        "Lock Seis",
        "Freeze the current seismic PSD (blue); new computes draw in red on top.\n"
        "Lock again to stack more curves — earlier locks are held (palette-\n"
        "colored) until Clear.  Archived CDF band fills collapse to their\n"
        "center line so old bands don't bury new results.")
    clear_seis_btn = _btn(
        "Clear Seis",
        "Remove ALL frozen seismic curves; new computes plot in blue again.")
    lock_infra_btn = _btn(
        "Lock Infra",
        "Freeze the current infrasound PSD (blue); new computes draw in red on top.\n"
        "Lock again to stack more curves — earlier locks are held (palette-\n"
        "colored) until Clear.  Archived CDF band fills collapse to their\n"
        "center line so old bands don't bury new results.")
    clear_infra_btn = _btn(
        "Clear Infra",
        "Remove ALL frozen infrasound curves; new computes plot in blue again.")

    # ── PSD plots — two stacked, independent subplots ─────────────────────────
    class _LogFreqAxis(pg.AxisItem):
        """Log-mode frequency axis that labels only 1/2/3/5 mantissas
        (0.01, 0.02, 0.03, 0.05, 0.1, ...) so tick text never runs
        together at wide ranges.  Linear mode is unaffected."""
        def logTickStrings(self, values, scale, spacing):
            out = []
            for v in values:
                m = int(round(10 ** (v - math.floor(v))))
                if m == 10:
                    m = 1
                if m in (1, 2, 3, 5):
                    out.append(f"{10 ** v:.6g}")
                else:
                    out.append("")
            return out

    def _mk_psd_plot(ylabel):
        w = pg.PlotWidget(axisItems={"bottom": _LogFreqAxis(orientation="bottom")})
        # The app-wide useOpenGL=True viewport mis-renders FillBetweenItem
        # (CDF band fills vanish after setRange applies even though the
        # paths stay valid).  These plots draw little data — use raster.
        w.useOpenGL(False)
        w.setBackground(theme.get('BG_CANVAS'))
        w.setMenuEnabled(False)
        w.setLogMode(x=True, y=False)
        w.setLabel('bottom', 'Frequency', units='Hz',
                   color=theme.get('AXIS_TEXT'), size='9pt')
        w.setLabel('left', ylabel,
                   color=theme.get('AXIS_TEXT'), size='9pt')
        w.hideAxis('top'); w.hideAxis('right')
        w.showGrid(x=True, y=True, alpha=0.15)
        for _s in ('left', 'bottom'):
            w.getAxis(_s).setPen(pg.mkPen(theme.get('AXIS_PEN')))
            w.getAxis(_s).setTextPen(pg.mkPen(theme.get('AXIS_TEXT')))
            w.getAxis(_s).setStyle(tickFont=QFont("Arial", 12))
        return w

    _SEIS_LBL  = 'PSD  (dB re 1 nm²/Hz)'
    _INFRA_LBL = 'PSD  (dB re 1 Pa²/Hz)'
    seis_pw  = _mk_psd_plot(_SEIS_LBL)
    infra_pw = _mk_psd_plot(_INFRA_LBL)
    outer.addWidget(seis_pw,  stretch=1)
    outer.addWidget(infra_pw, stretch=1)

    # ── Axis limit rows — right-aligned, seismic above / infrasound below ────
    from PySide6.QtWidgets import QGridLayout

    def _lim_entry(tip, dflt):
        e = QLineEdit(dflt)
        e.setFont(QFont("Arial", 10))
        e.setFixedWidth(96)
        e.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:1px 4px;")
        e.setToolTip(tip)
        return e

    def _lim_row(title, dflts):
        dx0, dx1, dy0, dy1 = dflts
        row = QWidget(); row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
        rl = QHBoxLayout(row); rl.setContentsMargins(0,0,0,0); rl.setSpacing(0)
        rl.addStretch()
        gw = QWidget(); gw.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
        from PySide6.QtWidgets import QSizePolicy
        gw.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        g  = QGridLayout(gw); g.setContentsMargins(0,0,0,0); g.setSpacing(3)
        xlbl = _lbl("X:"); xlbl.setFont(QFont("Arial", 10))
        ylbl = _lbl("Y:"); ylbl.setFont(QFont("Arial", 10))
        x0 = _lim_entry(f"{title} plot X min (Hz).  Blank = autoscale.", dx0)
        x1 = _lim_entry(f"{title} plot X max (Hz).  Blank = autoscale.", dx1)
        y0 = _lim_entry(f"{title} plot Y min (dB).  Blank = autoscale.", dy0)
        y1 = _lim_entry(f"{title} plot Y max (dB).  Blank = autoscale.", dy1)
        g.addWidget(xlbl, 0, 0, Qt.AlignmentFlag.AlignRight)
        g.addWidget(x0, 0, 1); g.addWidget(x1, 0, 2)
        g.addWidget(ylbl, 1, 0, Qt.AlignmentFlag.AlignRight)
        g.addWidget(y0, 1, 1); g.addWidget(y1, 1, 2)
        ab = QPushButton("Apply")
        ab.setFont(QFont("Arial", 10))
        ab.setFixedWidth(
            ab.fontMetrics().horizontalAdvance("Apply") + 18)
        ab.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:2px 0px;")
        ab.setToolTip(
            f"Apply the {title.lower()} plot axis limits — X in Hz, Y in dB.\n"
            "Blank boxes autoscale that axis.")
        g.addWidget(ab, 0, 3, 2, 1)
        rl.addWidget(gw)
        return row, (x0, x1, y0, y1), ab

    _seis_row,  _seis_lims,  seis_apply_btn  = _lim_row(
        "Seismic",    ("0.001", "60", "-100", "150"))
    _infra_row, _infra_lims, infra_apply_btn = _lim_row(
        "Infrasound", ("0.004", "25", "-130", "20"))
    # Seismic limits row sits above its plot; infrasound row below its plot.
    outer.insertWidget(outer.indexOf(seis_pw), _seis_row)
    outer.insertWidget(outer.indexOf(infra_pw) + 1, _infra_row)

    # Panel controls live left-aligned in their panel's limit row —
    # de-clutters the top of the dialog (insertWidget re-parents them).
    _srl = _seis_row.layout()
    _srl.setSpacing(8)
    for _i, _wdg in enumerate((seis_model_lbl, seis_noise_box,
                               lock_seis_btn, clear_seis_btn)):
        _srl.insertWidget(_i, _wdg)
    _irl = _infra_row.layout()
    _irl.setSpacing(8)
    for _i, _wdg in enumerate((infra_model_lbl, infra_noise_box,
                               lock_infra_btn, clear_infra_btn)):
        _irl.insertWidget(_i, _wdg)

    def _apply_limits(w, ents):
        x0e, x1e, y0e, y1e = ents
        def _f(e):
            t = e.text().strip()
            return float(t) if t else None
        try:
            x0, x1, y0, y1 = _f(x0e), _f(x1e), _f(y0e), _f(y1e)
        except ValueError:
            stat_lbl.setText("Axis limit parse error — enter numbers or leave blank for auto.")
            return
        vb = w.getViewBox()
        if x0 is not None and x1 is not None:
            if log_cb.isChecked():
                if x0 <= 0 or x1 <= 0:
                    stat_lbl.setText("X limits must be > 0 Hz with a log frequency axis.")
                    return
                x0, x1 = math.log10(x0), math.log10(x1)
            w.setXRange(x0, x1, padding=0)
        else:
            vb.enableAutoRange(x=True)
        if y0 is not None and y1 is not None:
            w.setYRange(y0, y1, padding=0)
        else:
            vb.enableAutoRange(y=True)
        if _DEBUG:
            try:
                _panels_now = panels
            except NameError:
                return   # initial applies run before the panels dict exists
            for _k2, _p2 in _panels_now.items():
                if _p2["pw"] is not w:
                    continue
                _bc = _p2.get("band_curves", {})
                _fl = _p2.get("band_fills", [])
                print(f"  [PSD] apply_limits panel={_k2} "
                      f"x=({x0},{x1}) y=({y0},{y1}) "
                      f"band_pts={[0 if _c.xData is None else len(_c.xData) for _c in _bc.values()]} "
                      f"fill_path_elems={[(0 if _f.path() is None else _f.path().elementCount()) for _f in _fl]} "
                      f"fill_visible={[_f.isVisible() for _f in _fl]}")

    seis_apply_btn.clicked.connect(lambda: _apply_limits(seis_pw, _seis_lims))
    infra_apply_btn.clicked.connect(lambda: _apply_limits(infra_pw, _infra_lims))

    # Live sync: the boxes always reflect the current view range (pan/zoom/
    # autorange).  Boxes being actively edited are left alone until the user
    # applies or clicks away.
    def _mk_lim_sync(pw_, ents):
        x0e, x1e, y0e, y1e = ents
        def _sync(*_a):
            (xr0, xr1), (yr0, yr1) = pw_.viewRange()
            if log_cb.isChecked():
                xr0, xr1 = 10.0 ** xr0, 10.0 ** xr1
            for e, v, fmt in ((x0e, xr0, "{:.4g}"), (x1e, xr1, "{:.4g}"),
                              (y0e, yr0, "{:.1f}"), (y1e, yr1, "{:.1f}")):
                if not e.hasFocus():
                    e.setText(fmt.format(v))
        return _sync

    _seis_lim_sync  = _mk_lim_sync(seis_pw,  _seis_lims)
    _infra_lim_sync = _mk_lim_sync(infra_pw, _infra_lims)
    # Apply the default limits on open BEFORE wiring the live sync so the
    # default box values are not overwritten with the empty-plot range.
    _apply_limits(infra_pw, _infra_lims)
    _apply_limits(seis_pw, _seis_lims)
    seis_pw.getViewBox().sigRangeChanged.connect(_seis_lim_sync)
    infra_pw.getViewBox().sigRangeChanged.connect(_infra_lim_sync)
    _seis_lim_sync()
    _infra_lim_sync()

    # Enter in any box applies immediately
    for _e in _seis_lims:
        _e.returnPressed.connect(lambda: _apply_limits(seis_pw, _seis_lims))
    for _e in _infra_lims:
        _e.returnPressed.connect(lambda: _apply_limits(infra_pw, _infra_lims))

    # PlotDataItems created once, updated on each compute / model change
    # Seismic panel: Peterson overlays + lock + live
    _nlnm_item = seis_pw.plot([], [], pen=pg.mkPen(
        theme.get('NOISE_MODEL_PETERSON'), width=1.2, style=Qt.PenStyle.DashLine))
    _nhnm_item = seis_pw.plot([], [], pen=pg.mkPen(
        theme.get('NOISE_MODEL_PETERSON'), width=1.2, style=Qt.PenStyle.DashLine))
    _seis_lock_item = seis_pw.plot([], [], pen=pg.mkPen(
        theme.get('PSD_CURVE'), width=1.5))   # frozen (blue)
    _seis_live_item = seis_pw.plot([], [], pen=pg.mkPen(
        theme.get('PSD_CURVE'), width=1.5))   # live

    # Infrasound panel: Bowman / Marty overlays + lock + live
    _noise_lo_item = infra_pw.plot([], [], pen=pg.mkPen(
        theme.get('NOISE_MODEL_BOWMAN_LO'), width=1.2, style=Qt.PenStyle.DashLine))
    _noise_hi_item = infra_pw.plot([], [], pen=pg.mkPen(
        theme.get('NOISE_MODEL_BOWMAN_HI'), width=1.2, style=Qt.PenStyle.DashLine))
    _infra_lock_item = infra_pw.plot([], [], pen=pg.mkPen(
        theme.get('PSD_CURVE'), width=1.5))   # frozen (blue)
    _infra_live_item = infra_pw.plot([], [], pen=pg.mkPen(
        theme.get('PSD_CURVE'), width=1.5))   # live

    # Microbarom band markers — positions depend on log vs linear mode
    _MB_LO_HZ = 0.1
    _MB_HI_HZ = 0.4
    _mb_lo_line = pg.InfiniteLine(
        pos=math.log10(_MB_LO_HZ), angle=90,
        pen=pg.mkPen(theme.get('PSD_MICROBAROM_MARKER'), width=1.0,
                     style=Qt.DotLine),
        label='0.1 Hz', labelOpts={'color': theme.get('PSD_MICROBAROM_MARKER'),
                                   'position': 0.95},
    )
    _mb_hi_line = pg.InfiniteLine(
        pos=math.log10(_MB_HI_HZ), angle=90,
        pen=pg.mkPen(theme.get('PSD_MICROBAROM_MARKER'), width=1.0,
                     style=Qt.DotLine),
        label='0.4 Hz', labelOpts={'color': theme.get('PSD_MICROBAROM_MARKER'),
                                   'position': 0.95},
    )
    _mb_lo_line.hide(); _mb_hi_line.hide()
    infra_pw.addItem(_mb_lo_line); infra_pw.addItem(_mb_hi_line)

    def _on_log_toggle(checked):
        seis_pw.setLogMode(x=bool(checked), y=False)
        infra_pw.setLogMode(x=bool(checked), y=False)
        lo = math.log10(_MB_LO_HZ) if checked else _MB_LO_HZ
        hi = math.log10(_MB_HI_HZ) if checked else _MB_HI_HZ
        _mb_lo_line.setValue(lo)
        _mb_hi_line.setValue(hi)

    log_cb.stateChanged.connect(_on_log_toggle)

    # ── Status / result labels ────────────────────────────────────────────────
    res_lbl = QLabel("Select a channel, set the noise window, and click Compute PSD.")
    res_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; padding:2px 0px;")
    res_lbl.setWordWrap(True)

    stat_lbl = QLabel("")
    stat_lbl.setFont(QFont("Arial", 12))
    stat_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")

    # ── Bottom row: result/status labels (left) + panel/Close buttons (right) ─
    bot_w = QWidget(); bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w); bot_l.setContentsMargins(0,2,0,0)
    _lbls_w = QWidget()
    _lbls_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    _lbls_l = QVBoxLayout(_lbls_w)
    _lbls_l.setContentsMargins(0,0,0,0); _lbls_l.setSpacing(0)
    _lbls_l.addWidget(res_lbl)
    _lbls_l.addWidget(stat_lbl)
    bot_l.addWidget(_lbls_w, stretch=1)
    bot_l.addStretch()

    def _show_btn(text, tip):
        b = QPushButton(text)
        b.setFont(mono)
        b.setCheckable(True)
        b.setChecked(True)
        b.setStyleSheet(
            f"QPushButton {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 10px; }}"
            f"QPushButton:checked {{ background:{theme.get('ACCENT')}; "
            f"color:{theme.fg_for('ACCENT')}; }}")
        b.setToolTip(tip)
        bot_l.addWidget(b)
        return b

    show_seis_btn  = _show_btn(
        "Seismic",
        "Show/hide the seismic subplot (e.g. for screenshots).\n"
        "At least one panel always stays visible.")
    show_infra_btn = _show_btn(
        "Infrasound",
        "Show/hide the infrasound subplot (e.g. for screenshots).\n"
        "At least one panel always stays visible.")

    def _toggle_panel(btn, other, pw_, lim_row):
        def _f(on):
            if not on and not other.isChecked():
                # Never allow both panels off — re-check silently.
                btn.blockSignals(True)
                btn.setChecked(True)
                btn.blockSignals(False)
                stat_lbl.setText("At least one panel must remain visible.")
                return
            pw_.setVisible(on)
            lim_row.setVisible(on)
        return _f

    show_seis_btn.toggled.connect(
        _toggle_panel(show_seis_btn, show_infra_btn, seis_pw, _seis_row))
    show_infra_btn.toggled.connect(
        _toggle_panel(show_infra_btn, show_seis_btn, infra_pw, _infra_row))
    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for('BG_INPUT')}; border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # ── Noise model helpers ───────────────────────────────────────────────────
    def _current_output():
        idx = out_box.currentIndex()
        return _PSD_OUT_KEYS[idx] if 0 <= idx < len(_PSD_OUT_KEYS) else "VEL"

    # ── Pool resolution: selection wins, dropdown is the fallback ────────────
    def _selected_pool():
        """Loaded traces whose lanes are selected in the viewer."""
        vsel = _st.state.get("selected_traces") or set()
        if not vsel:
            return []
        from ..dsp import slot_id as _slot_id
        return [t for t in _st.state["unique_traces"] if _slot_id(t) in vsel]

    _refsta_cache = {}

    def _refsta_of(sta, epoch):
        """Strict epoch-aware REFSTA lookup (same rules as FK); None when
        the station has no refsta or IS its own refsta."""
        key = (sta, int(epoch))
        if key in _refsta_cache:
            return _refsta_cache[key]
        ref = None
        db_now = _st._db[0]
        if db_now is not None:
            try:
                s_row = db_now.get_site(sta, epoch)
            except Exception as exc:
                if _DEBUG:
                    print(f"  [PSD] get_site({sta}) failed: {exc}")
                s_row = None
            if s_row is not None:
                r = (s_row.get('refsta') or '').strip()
                if r and r not in ('-', sta):
                    ref = r
        _refsta_cache[key] = ref
        return ref

    def _array_group(pool):
        """(refsta, element traces) when the pool's station belongs to a
        multi-element REFSTA group among loaded traces sharing NET/CHAN,
        else None."""
        if not pool:
            return None
        s0 = pool[0].stats
        ref = _refsta_of(s0.station, float(s0.starttime))
        if not ref:
            return None
        elems = [t for t in _st.state["unique_traces"]
                 if t.stats.network == s0.network
                 and t.stats.channel == s0.channel
                 and _refsta_of(t.stats.station, float(t.stats.starttime)) == ref]
        if len({t.stats.station for t in elems}) < 2:
            return None
        return ref, elems

    def _resolve_pool(expand_array=False):
        """Returns (pool, disp_id, err).  Viewer selection wins; with no
        selection the Channel dropdown pools every matching trace.  Mixed
        NET.LOC.CHAN selections refuse.  With expand_array=True and the
        array checkbox on, the pool grows to the whole REFSTA group."""
        sel = _selected_pool()
        if sel:
            groups = {(t.stats.network, t.stats.location, t.stats.channel)
                      for t in sel}
            if len(groups) > 1:
                return None, None, ("Selection mixes channels — select lanes "
                                    "of one NET.LOC.CHAN group "
                                    "(or clear the selection).")
            pool = sel
        else:
            tid = ch_box.currentText().split(" (")[0].strip()
            pool = [t for t in _st.state["unique_traces"] if t.id == tid]
            if not pool:
                return None, None, "Selected channel not found in loaded data."
        s0 = pool[0].stats
        if expand_array and arr_cb.isVisible() and arr_cb.isChecked():
            grp = _array_group(pool)
            if grp:
                ref, elems = grp
                return elems, f"{s0.network}.{ref}..{s0.channel}", None
        stas = sorted({t.stats.station for t in pool})
        if len(stas) > 1:
            ref = _refsta_of(s0.station, float(s0.starttime))
            if ref:
                # Partial element subsets are labeled honestly (locked-curve
                # labels persist) — "IS53·2of3" ≠ the whole array.
                grp = _array_group(pool)
                n_full = (len({t.stats.station for t in grp[1]})
                          if grp else len(stas))
                name = (ref if len(stas) >= n_full
                        else f"{ref}·{len(stas)}of{n_full}")
            else:
                name = f"{len(stas)}stas"
            return pool, f"{s0.network}.{name}..{s0.channel}", None
        return pool, pool[0].id, None

    def _update_resolution():
        """Refresh the live readout + array offer from the current
        selection / dropdown / window state."""
        sel_active = bool(_selected_pool())
        ch_box.setEnabled(not sel_active)
        pool, disp_id, err = _resolve_pool()
        if err:
            arr_cb.setVisible(False)
            readout_lbl.setText(f"→ {err}")
            return
        grp = _array_group(pool)
        if grp:
            ref, elems = grp
            n_el = len({t.stats.station for t in elems})
            arr_cb.setText(f"Pool whole array ({ref} · {n_el} elem)")
            arr_cb.setVisible(True)
            if arr_cb.isChecked():
                s0 = pool[0].stats
                pool = elems
                disp_id = f"{s0.network}.{ref}..{s0.channel}"
        else:
            arr_cb.setVisible(False)
        n_tot = len(pool)
        w0, w1, w_rel = _parse_win()
        if w0 is not None:
            if w1 > w0:
                # Same overlap rule as _compute_pool — the count the
                # readout promises is the count the compute will use.
                # Relative mode: the window is per-trace offsets, so
                # overlap is checked against each trace's own span.
                def _in_win(t):
                    a0, a1 = _trace_win(t, w0, w1, w_rel)
                    return (float(t.stats.starttime) < a1
                            and float(t.stats.endtime) > a0)
                n_in = sum(1 for t in pool if _in_win(t))
                _rel_note = " (rel)" if w_rel else ""
                cnt = (f"{n_in}/{n_tot} trace{'s' if n_tot != 1 else ''} "
                       f"in window{_rel_note}")
            else:
                cnt = f"{n_tot} trace{'s' if n_tot != 1 else ''} · bad window"
        else:
            cnt = f"{n_tot} trace{'s' if n_tot != 1 else ''} · full extent"
        sr = pool[0].stats.sampling_rate
        suffix = " · by selection" if sel_active else ""
        readout_lbl.setText(f"→ {cnt} · {disp_id} ({sr:g} Hz){suffix}")

    def _current_chan_code():
        sel = _selected_pool()
        if sel:
            return sel[0].stats.channel
        tid = ch_box.currentText().split(" (")[0]
        return tid.split('.')[-1] if '.' in tid else tid

    # Per-panel state: plot widget, live/lock curve items, last computed PSD
    # (freqs, psd_db, desc), locked-curve description (None = unlocked), and
    # units of the most recent compute ("COUNTS", "PRESSURE", "VEL", …).
    panels = {
        "seis":  {"pw": seis_pw,  "live": _seis_live_item,
                  "lock": _seis_lock_item,  "last": None,
                  "locked_desc": None, "output": None,
                  "name": "seismic",    "dflt_lbl": _SEIS_LBL},
        "infra": {"pw": infra_pw, "live": _infra_live_item,
                  "lock": _infra_lock_item, "last": None,
                  "locked_desc": None, "output": None,
                  "name": "infrasound", "dflt_lbl": _INFRA_LBL},
    }

    # NET.STA.LOC.CHAN stamps in each panel's top-right corner, colored to
    # match their curve: blue = locked (or live with no lock), red = live
    # curve plotted over a lock.  Anchored to the ViewBox in widget coords,
    # so they stay pinned regardless of pan/zoom/resize.
    def _grow_corner_labels(pw_, labs, corner, n):
        """Append LabelItems until labs has n rows (lock stacking can need
        arbitrarily many)."""
        vb = pw_.getPlotItem().getViewBox()
        cx, cy = corner
        while len(labs) < n:
            row = len(labs)
            lab = pg.LabelItem(justify='right' if cx else 'left')
            lab.setParentItem(vb)
            dy = (4 + 18 * row) if cy == 0 else -(4 + 18 * row)
            lab.anchor(itemPos=corner, parentPos=corner,
                       offset=(-6 if cx else 6, dy))
            labs.append(lab)

    def _mk_corner_labels(pw_, corner):
        # corner: (1, 0) = top-right, (0, 1) = bottom-left
        labs = []
        _grow_corner_labels(pw_, labs, corner, 2)
        return labs

    # Segment-statistics items (SAC2PSD style): dashed ±1σ flanks and CDF
    # percentile band fills.  Band fills connect pairs of invisible percentile
    # curves — empty curves mean empty fills, so no show/hide juggling.
    def _mk_stat_items(pw_, z=-10):
        d = {}
        _dash = pg.mkPen(theme.get('PSD_CURVE'), width=1.0,
                         style=Qt.PenStyle.DashLine)
        d["sig_lo"] = pw_.plot([], [], pen=_dash)
        d["sig_hi"] = pw_.plot([], [], pen=_dash)
        bc = {}
        for p in (5, 20, 40, 60, 80, 95):
            # NOTE: pen must not be None — pyqtgraph skips updating the
            # underlying PlotCurveItem for penless PlotDataItems, which
            # leaves the FillBetweenItems connecting empty paths.  A fully
            # transparent pen keeps the curve invisible but populated.
            bc[p] = pw_.plot([], [], pen=pg.mkPen((0, 0, 0, 0)))
        # SAC2PSD band colors: blue 5–95, tan 20–80, orange 40–60 (opaque,
        # like the original figures — the bands stack, so no alpha needed)
        fills = []
        for lo, hi, rgba in ((5, 95, (153, 199, 236, 255)),
                             (20, 80, (255, 250, 210, 255)),
                             (40, 60, (245, 162, 117, 255))):
            fill = pg.FillBetweenItem(bc[lo], bc[hi], brush=pg.mkBrush(*rgba))
            fill.setZValue(z)
            pw_.addItem(fill)
            fills.append(fill)
        d["band_curves"] = bc
        d["band_fills"]  = fills
        return d

    for _k in panels:
        panels[_k].update(_mk_stat_items(panels[_k]["pw"]))
        # Frozen (locked) statistics — a second item set drawn UNDER the
        # live one (z=-11) so a new compute plots on top of the snapshot.
        _lk = _mk_stat_items(panels[_k]["pw"], z=-11)
        panels[_k]["lock_sig_lo"]      = _lk["sig_lo"]
        panels[_k]["lock_sig_hi"]      = _lk["sig_hi"]
        panels[_k]["lock_band_curves"] = _lk["band_curves"]
        panels[_k]["lock_band_fills"]  = _lk["band_fills"]
        panels[_k]["id_labels"]  = _mk_corner_labels(panels[_k]["pw"], (1, 0))
        panels[_k]["win_labels"] = _mk_corner_labels(panels[_k]["pw"], (0, 1))
        panels[_k]["live_id"]    = None
        panels[_k]["lock_id"]    = None
        panels[_k]["live_win"]   = None
        panels[_k]["lock_win"]   = None
        panels[_k]["stats"]      = None
        panels[_k]["lock_stats"] = None
        panels[_k]["lock_mode"]  = None
        panels[_k]["live_mode"]  = None
        panels[_k]["desc"]       = None
        # Stack of earlier locks — dicts of frozen plot items + label info.
        # Locking while locked pushes the old snapshot here; Clear empties it.
        panels[_k]["archive"]    = []

    def _fmt_win(t0_ep, t1_ep):
        """Compact time window, e.g. '2025-10-10 12:32:05–13:27:41'."""
        a, b = UTCDateTime(t0_ep), UTCDateTime(t1_ep)
        if (a.year, a.julday) == (b.year, b.julday):
            return f"{a.strftime('%Y-%m-%d %H:%M:%S')}\u2013{b.strftime('%H:%M:%S')}"
        # Keep the year on the end date when the window crosses a year
        # boundary (e.g. 2013-06-10 … 2015-01-01).
        _b_fmt = '%m-%d %H:%M:%S' if a.year == b.year else '%Y-%m-%d %H:%M:%S'
        return (f"{a.strftime('%Y-%m-%d %H:%M:%S')} \u2013 "
                f"{b.strftime(_b_fmt)}")

    def _refresh_id_stamps(key):
        pan = panels[key]
        rows = []   # (trace_id, window_str, color)
        for arc in pan["archive"]:      # oldest locks at the top
            if arc["id"]:
                rows.append((arc["id"], arc["win"], arc["color"]))
        if pan["locked_desc"] and pan["lock_id"]:
            rows.append((pan["lock_id"], pan["lock_win"],
                         theme.get('PSD_CURVE')))
        if pan["live_id"]:
            rows.append((pan["live_id"], pan["live_win"],
                         theme.get('PSD_CURVE_LOCKED_NEW')
                         if pan["locked_desc"] else theme.get('PSD_CURVE')))
        # Compact: beyond 3 rows the stamps get busy (e.g. 25 stacked event
        # PSDs), so keep the two newest (current lock + live) and collapse
        # the older archives into one dim summary row.  Same-channel stacks
        # read "AK.NIKH.BHZ ×23" instead of a generic count.
        if len(rows) > 3:
            old, keep = rows[:-2], rows[-2:]
            ids = {r[0] for r in old}
            if len(ids) == 1:
                id_txt = f"{next(iter(ids))} ×{len(old)}"
            else:
                id_txt = f"+{len(old)} more locked"
            rows = [(id_txt, f"{len(old)} earlier windows", '#7f7f7f')] + keep
        _grow_corner_labels(pan["pw"], pan["id_labels"], (1, 0), len(rows))
        _grow_corner_labels(pan["pw"], pan["win_labels"], (0, 1), len(rows))
        # Top-right: trace IDs, top-down
        for i, lab in enumerate(pan["id_labels"]):
            if i < len(rows):
                lab.setText(rows[i][0], color=rows[i][2],
                            size='10pt', bold=True)
            else:
                lab.setText("")
        # Bottom-left: time windows, stacked upward from the bottom in the
        # same visual order as the IDs (lock above live).
        for j, lab in enumerate(pan["win_labels"]):    # j = 0 is bottom-most
            k = len(rows) - 1 - j
            if 0 <= k < len(rows) and rows[k][1]:
                lab.setText(rows[k][1], color=rows[k][2],
                            size='9pt', bold=True)
            else:
                lab.setText("")

    # ── Display rendering: PSD / Mean ± 1σ / CDF bands ────────────────────────
    def _render_display(key):
        """Redraw the panel's live curve + statistics from stored stats,
        honoring the Display combo.  The locked snapshot renders in the
        mode it was locked in (pan['lock_mode']) — "Lock freezes exactly
        what is on screen" — so the Display combo only drives the live
        curve.  pan['last'] tracks the *displayed* live curve so Lock
        freezes exactly what is on screen."""
        pan  = panels[key]
        st   = pan["stats"]
        lst  = pan["lock_stats"]
        # Live mode is PER PANEL — the Display combo only writes it for the
        # panel of the currently selected channel, so restyling the seismic
        # live curve never drags the infrasound live curve along (or vice
        # versa).  0 = PSD, 1 = ±1σ, 2 = CDF.
        mode = pan.get("live_mode")
        if mode is None:
            mode = disp_box.currentIndex()
        # Locked curve keeps the mode it was locked in (falls back to the
        # live mode for locks that predate lock_mode).
        lmode = pan.get("lock_mode")
        if lmode is None:
            lmode = mode
        # Center line (mean/median) in the statistics modes: black on light
        # themes / white on dark, so it stands apart from the colored ±1σ
        # flanks and the percentile band fills.  In CDF mode the median's
        # bin-to-bin wiggle is often wider than the 40–60% band, so an
        # opaque line would bury the orange fill — draw it thin and
        # semi-transparent there instead.
        center_c = theme.fg_for(theme.get('BG_CANVAS'))
        def _center_pen(m):
            if m == 2:
                _c = pg.mkColor(center_c)
                _c.setAlpha(150)
                return pg.mkPen(_c, width=1.0)
            return pg.mkPen(center_c, width=1.5)
        pan["sig_lo"].setData([], [])
        pan["sig_hi"].setData([], [])
        for _c in pan["band_curves"].values():
            _c.setData([], [])
        # Clearing a penless/transparent curve does not propagate to the
        # FillBetweenItem paths, so hide the fills explicitly outside CDF mode.
        for _f in pan["band_fills"]:
            _f.setVisible(mode == 2 and st is not None)
        # Percentile legend: visible while bands are on screen in either
        # panel (live or lock).
        pan["show_pct"] = ((mode == 2 and st is not None)
                           or (lmode == 2 and lst is not None))
        pct_legend_lbl.setVisible(
            any(p.get("show_pct") for p in panels.values()))
        live_color = (theme.get('PSD_CURVE_LOCKED_NEW')
                      if pan["locked_desc"] else theme.get('PSD_CURVE'))
        if st is not None:
            freqs = st["freqs"]
            if mode == 2:
                y = st["pct_db"][50]         # median
                bc = pan["band_curves"]
                for p in (5, 20, 40, 60, 80, 95):
                    bc[p].setData(freqs, st["pct_db"][p])
            elif mode == 1:
                # dB-space mean ± σ — consistent with the CDF bands
                y = st.get("mean_db", st["psd_db"])
                _dash = pg.mkPen(live_color, width=1.0,
                                 style=Qt.PenStyle.DashLine)
                pan["sig_lo"].setPen(_dash)
                pan["sig_hi"].setPen(_dash)
                pan["sig_lo"].setData(freqs, y - st["std_db"])
                pan["sig_hi"].setData(freqs, y + st["std_db"])
            else:
                y = st["psd_db"]             # Welch mean (linear space)
            pan["live"].setPen(_center_pen(mode) if mode
                               else pg.mkPen(live_color, width=1.5))
            pan["live"].setData(freqs, y)
            pan["last"] = (freqs, y, pan["desc"])
        # Locked snapshot: render in its own frozen mode (lock_mode), not
        # the Display combo — noise CDF bands stay bands under a clean
        # signal line, and vice versa, regardless of lock order.
        # (A lock without stats — pass-through data — keeps its frozen curve.)
        _clear_lock_stats(pan)
        for _f in pan["lock_band_fills"]:
            _f.setVisible(lmode == 2 and lst is not None)
        if lst is not None:
            lf = lst["freqs"]
            if lmode == 2:
                ly = lst["pct_db"][50]
                for p in (5, 20, 40, 60, 80, 95):
                    pan["lock_band_curves"][p].setData(lf, lst["pct_db"][p])
            elif lmode == 1:
                ly = lst.get("mean_db", lst["psd_db"])
                _dash = pg.mkPen(theme.get('PSD_CURVE'), width=1.0,
                                 style=Qt.PenStyle.DashLine)
                pan["lock_sig_lo"].setPen(_dash)
                pan["lock_sig_hi"].setPen(_dash)
                pan["lock_sig_lo"].setData(lf, ly - lst["std_db"])
                pan["lock_sig_hi"].setData(lf, ly + lst["std_db"])
            else:
                ly = lst["psd_db"]
            pan["lock"].setPen(_center_pen(lmode) if lmode
                               else pg.mkPen(theme.get('PSD_CURVE'), width=1.5))
            pan["lock"].setData(lf, ly)

    def _on_disp_changed(idx):
        """Display combo drives ONLY the live curve of the panel matching
        the selected channel — the other panel and all locked snapshots
        keep the modes they were computed/locked in."""
        key = ("infra" if _is_infrasound_channel(_current_chan_code())
               else "seis")
        panels[key]["live_mode"] = idx
        _render_display(key)

    disp_box.currentIndexChanged.connect(_on_disp_changed)

    # ── Lock PSD: freeze current curve (blue), new computes draw red on top ───
    def _clear_lock_stats(pan):
        pan["lock_sig_lo"].setData([], [])
        pan["lock_sig_hi"].setData([], [])
        for _c in pan["lock_band_curves"].values():
            _c.setData([], [])
        for _f in pan["lock_band_fills"]:
            _f.setVisible(False)

    # Colors for archived (stacked) locks — avoids the blue/red used by the
    # current lock and live curve, readable on light and dark themes.
    _ARCHIVE_COLORS = ['#2ca02c', '#9467bd', '#ff7f0e', '#17becf',
                       '#e377c2', '#8c564b', '#bcbd22', '#7f7f7f']

    def _archive_lock(key):
        """Push the current locked snapshot down into the archive stack so
        the lock slot can take a new curve — locks hold forever until Clear.
        Archived snapshots keep their center line (and ±1σ flanks if those
        were shown); CDF band fills are dropped so opaque old bands don't
        bury newer results."""
        pan = panels[key]
        pw_ = pan["pw"]
        x, y = pan["lock"].getData()
        if x is None or not len(x):
            return
        color = _ARCHIVE_COLORS[len(pan["archive"]) % len(_ARCHIVE_COLORS)]
        items = []
        it = pw_.plot(x, y, pen=pg.mkPen(color, width=1.2))
        it.setZValue(-12 - len(pan["archive"]))
        items.append(it)
        for src in (pan["lock_sig_lo"], pan["lock_sig_hi"]):
            sx, sy = src.getData()
            if sx is not None and len(sx):
                fl = pw_.plot(sx, sy, pen=pg.mkPen(
                    color, width=1.0, style=Qt.PenStyle.DashLine))
                fl.setZValue(-12 - len(pan["archive"]))
                items.append(fl)
        pan["archive"].append({"items": items, "id": pan["lock_id"],
                               "win": pan["lock_win"], "color": color,
                               "desc": pan["locked_desc"]})

    def _lock_psd(key):
        pan = panels[key]
        if pan["last"] is None:
            stat_lbl.setText(
                f"Nothing new to lock on the {pan['name']} panel — "
                "compute a PSD first.")
            return
        # Already locked?  Stack: archive the old snapshot, then take the
        # lock slot for the current live curve.
        if pan["locked_desc"] is not None:
            _archive_lock(key)
        freqs, psd_db, desc = pan["last"]
        pan["lock"].setPen(pg.mkPen(theme.get('PSD_CURVE'), width=1.5))
        pan["lock"].setData(freqs, psd_db)
        # Hand the statistics to the lock and freeze the Display mode it
        # was locked in — later Display changes only restyle the live curve.
        pan["lock_stats"] = pan["stats"]
        # Freeze the mode this panel's live curve is actually displayed in
        # (per-panel live_mode), not the global combo — the combo may have
        # last been aimed at the OTHER panel.
        pan["lock_mode"]  = (pan.get("live_mode")
                             if pan.get("live_mode") is not None
                             else disp_box.currentIndex())
        _clear_lock_stats(pan)
        pan["live"].setData([], [])
        pan["live"].setPen(pg.mkPen(theme.get('PSD_CURVE_LOCKED_NEW'), width=1.5))
        pan["locked_desc"] = desc
        pan["lock_id"]  = pan["live_id"]
        pan["lock_win"] = pan["live_win"]
        pan["live_id"]  = None
        pan["live_win"] = None
        # Statistics belong to the live curve — the frozen curve is a snapshot.
        pan["stats"] = None
        pan["last"]  = None
        _render_display(key)
        _refresh_id_stamps(key)
        _held = len(pan["archive"]) + 1
        _note = f" ({_held} curves held)" if _held > 1 else ""
        stat_lbl.setText(
            f"Locked (blue): {desc}{_note} — next compute plots in red.")

    def _clear_lock(key):
        pan = panels[key]
        for arc in pan["archive"]:
            for it in arc["items"]:
                pan["pw"].removeItem(it)
        pan["archive"].clear()
        pan["lock"].setData([], [])
        pan["lock_stats"] = None
        pan["lock_mode"]  = None
        _clear_lock_stats(pan)
        pan["live"].setPen(pg.mkPen(theme.get('PSD_CURVE'), width=1.5))
        pan["locked_desc"] = None
        pan["lock_id"]  = None
        pan["lock_win"] = None
        _render_display(key)
        _refresh_id_stamps(key)
        stat_lbl.setText(f"{pan['name'].capitalize()} locks cleared.")

    lock_seis_btn.clicked.connect(lambda: _lock_psd("seis"))
    clear_seis_btn.clicked.connect(lambda: _clear_lock("seis"))
    lock_infra_btn.clicked.connect(lambda: _lock_psd("infra"))
    clear_infra_btn.clicked.connect(lambda: _clear_lock("infra"))

    def _clear_noise_overlays():
        _nlnm_item.setData([], [])
        _nhnm_item.setData([], [])
        _noise_lo_item.setData([], [])
        _noise_hi_item.setData([], [])
        _mb_lo_line.hide(); _mb_hi_line.hide()

    def _update_noise_overlays():
        """Redraw both panels' noise model overlays from their combo selections."""
        _clear_noise_overlays()
        parts = []

        # Seismic panel
        smodel = seis_noise_box.currentText()
        if smodel == "Peterson NLNM/NHNM":
            # Use the units of the panel's last computed PSD if there is one —
            # the combo is irrelevant when the plotted data is raw counts.
            output = panels["seis"]["output"] or _current_output()
            if output in ("COUNTS", "PRESSURE"):
                # Draw in displacement units so the reference is visible
                output = "DISP"
            pnl, dnl, pnh, dnh = _peterson_curves(output)
            if pnl is not None:
                _nlnm_item.setData(pnl, dnl)
                _nhnm_item.setData(pnh, dnh)
                parts.append("Gray dashed = Peterson NLNM / NHNM")
            else:
                parts.append("Peterson curves not available for this output type.")

        # Infrasound panel
        imodel = infra_noise_box.currentText()
        if imodel == "IDC (Brown et al.)":
            _idc = _idc_infra_curves()
            if _idc is None:
                parts.append("IDC infrasound models not in this ObsPy version.")
            else:
                f_lo, db_lo, f_hi, db_hi = _idc
                _noise_lo_item.setData(f_lo, db_lo)
                _noise_hi_item.setData(f_hi, db_hi)
                parts.append("Red/orange dashed = IDC infrasound LNM / HNM "
                             "(Brown et al.)")
        elif imodel == "Bowman 2005":
            f_lo, db_lo, f_hi, db_hi = _bowman_curves()
            _noise_lo_item.setData(f_lo, db_lo)
            _noise_hi_item.setData(f_hi, db_hi)
            parts.append("Red/orange dashed = Bowman 2005 LNM / HNM")
        elif imodel == "Marty 2019":
            f, db = _marty_curves()
            _noise_lo_item.setData(f, db)
            parts.append("Red dashed = Marty 2019 IMS noise model")
        elif imodel.startswith("Wenz 1962"):
            f_lo, db_lo, f_hi, db_hi = _wenz_curves()
            _noise_lo_item.setData(f_lo, db_lo)
            _noise_hi_item.setData(f_hi, db_hi)
            parts.append("Red/orange dashed = Wenz 1962 quiet / heavy "
                         "shipping+wind (dB re 1 Pa²/Hz)")
        elif imodel == "Microbarom Band":
            _mb_lo_line.show(); _mb_hi_line.show()
            parts.append("Purple dotted = Microbarom band (0.1 – 0.4 Hz)")
        elif imodel.startswith("Raspet"):
            _, msg = _raspet_stub()
            parts.append(msg)

        stat_lbl.setText("   ·   ".join(parts))

    def _gate_output_items(is_infra):
        """Disable Output quantities that make no unit sense for the
        channel type: Pressure is pressure-sensor-only, VEL/DISP/ACC are
        seismic-only.  Counts (raw) is always valid."""
        model = out_box.model()
        for i, k in enumerate(_PSD_OUT_KEYS):
            it = model.item(i)
            if it is None:
                continue
            if k == "COUNTS":
                it.setEnabled(True)
            elif k == "PRESSURE":
                it.setEnabled(is_infra)
            else:                      # VEL / DISP / ACC
                it.setEnabled(not is_infra)

    _last_infra = [None]

    def _on_channel_change(*_a):
        """Auto-set output type when the resolved channel TYPE changes
        (viewer selection or dropdown) and refresh the live readout.
        Same-type changes keep the user's Output pick (e.g. Counts)."""
        is_infra = _is_infrasound_channel(_current_chan_code())
        _gate_output_items(is_infra)
        if is_infra != _last_infra[0]:
            _last_infra[0] = is_infra
            if is_infra and "PRESSURE" in _PSD_OUT_KEYS:
                out_box.setCurrentIndex(_PSD_OUT_KEYS.index("PRESSURE"))
            elif not is_infra and "VEL" in _PSD_OUT_KEYS:
                out_box.setCurrentIndex(_PSD_OUT_KEYS.index("VEL"))
        _update_noise_overlays()
        _update_resolution()

    # Wire channel / output / noise model / selection / window changes
    ch_box.currentIndexChanged.connect(_on_channel_change)
    out_box.currentIndexChanged.connect(_update_noise_overlays)
    seis_noise_box.currentIndexChanged.connect(_update_noise_overlays)
    infra_noise_box.currentIndexChanged.connect(_update_noise_overlays)
    arr_cb.toggled.connect(lambda _c: _update_resolution())
    t0_entry.textChanged.connect(lambda _t: _update_resolution())
    t1_entry.textChanged.connect(lambda _t: _update_resolution())

    # ── Receive result on GUI thread ──────────────────────────────────────────
    def _route_key(output, trace_id):
        # Route a result to a panel by output units — PRESSURE → infrasound,
        # COUNTS → by channel type, everything else (VEL/DISP/ACC) → seismic.
        if output == "PRESSURE":
            return "infra"
        if output == "COUNTS":
            return ("infra" if _is_infrasound_channel(
                trace_id.split('.')[-1]) else "seis")
        return "seis"

    def _on_batch_result(payload):
        """Archive one magnitude-colored batch curve (GUI thread)."""
        key = _route_key(payload["output"], payload["trace_id"])
        pan = panels[key]
        pan["output"] = payload["output"]
        pan["pw"].setLabel(
            'left',
            ('PSD  (dB re 1 count²/Hz)' if payload["output"] == "COUNTS"
             else pan["dflt_lbl"]),
            color=theme.get('AXIS_TEXT'), size='9pt')
        it = pan["pw"].plot(payload["freqs"], payload["psd_db"],
                            pen=pg.mkPen(payload["color"], width=1.1))
        it.setZValue(-12 - len(pan["archive"]))
        mag = payload.get("mag")
        win = (_fmt_win(payload["t0"], payload["t1"])
               if "t0" in payload else None)
        if win and mag is not None:
            win += f" · M{mag:.1f}"
        _mag_s = f" · M{mag:.1f}" if mag is not None else ""
        pan["archive"].append({
            "items": [it], "id": payload["trace_id"], "win": win,
            "color": payload["color"],
            "desc": f"{payload['trace_id']}{_mag_s}"})
        _refresh_id_stamps(key)
        stat_lbl.setText(
            f"Batch PSD {payload['batch_i']}/{payload['batch_n']} · "
            f"{payload['trace_id']}{_mag_s}")

    def _on_psd_done(payload):
        if payload.get("dlg_id") != dlg_id:
            return
        if payload.get("batch_done"):
            compute_btn.setEnabled(True)
            batch_btn.setEnabled(True)
            _update_noise_overlays()
            if payload.get("m_lo") is not None:
                stat_lbl.setText(
                    f"Batch PSD done: {payload['n']} curves held · "
                    f"M{payload['m_lo']:.1f} (blue) → M{payload['m_hi']:.1f} "
                    "(red) · Clear removes them all.")
            else:
                stat_lbl.setText(
                    f"Batch PSD done: {payload['n']} curves held "
                    "(no magnitudes matched — gray) · Clear removes them all.")
            return
        if payload.get("batch"):
            _on_batch_result(payload)
            return
        compute_btn.setEnabled(True)
        batch_btn.setEnabled(True)
        if "error" in payload:
            stat_lbl.setText(payload["error"])
            return

        output = payload["output"]
        key = _route_key(output, payload["trace_id"])
        pan = panels[key]
        pan["output"] = output

        # Y-axis label must reflect the units actually plotted, not the
        # combo selection (raw data is counts regardless of the combo).
        if output == "COUNTS":
            pan["pw"].setLabel('left', 'PSD  (dB re 1 count²/Hz)',
                               color=theme.get('AXIS_TEXT'), size='9pt')
        else:
            pan["pw"].setLabel('left', pan["dflt_lbl"],
                               color=theme.get('AXIS_TEXT'), size='9pt')

        # Refresh noise overlays (Peterson may depend on output)
        _update_noise_overlays()

        resp_note = "" if payload["removed"] else "  (raw — response not removed in viewer)"
        dur_s     = payload["duration"]
        pan["desc"]  = f"{payload['trace_id']} · {dur_s:.0f} s · {output}"
        pan["stats"] = payload
        # A fresh compute adopts the combo's current mode for THIS panel —
        # the user set the combo with this computation in mind.
        pan["live_mode"] = disp_box.currentIndex()
        _render_display(key)
        pan["live_id"]  = payload["trace_id"]
        ntr     = payload.get("ntraces", 1)
        # Total pooled data time, human-scaled.
        if dur_s >= 7200:
            tot_note = f"{dur_s / 3600.0:.1f} h pooled"
        elif dur_s >= 120:
            tot_note = f"{dur_s / 60.0:.1f} min pooled"
        else:
            tot_note = f"{dur_s:.0f} s pooled"
        pool_note = f"{ntr} traces · {tot_note}" if ntr > 1 else tot_note
        # Per-curve corner stamp: time span + pooled totals — each curve
        # (live and locked) keeps its own numbers.
        pan["live_win"] = ((f"{_fmt_win(payload['t0'], payload['t1'])} · "
                            f"{pool_note}")
                           if "t0" in payload else None)
        _refresh_id_stamps(key)
        _nheld = len(pan["archive"]) + (1 if pan["locked_desc"] else 0)
        if _nheld > 1:
            lock_note = f"   [{_nheld} locked, newest: {pan['locked_desc']}]"
        elif _nheld:
            lock_note = f"   [locked: {pan['locked_desc']}]"
        else:
            lock_note = ""
        # Units live on the y-axis label — repeating them here is clutter.
        res_lbl.setText(
            f"{payload['trace_id']}  ·  {pool_note}{resp_note}{lock_note}"
        )

    s = _sigs_ref()
    if s: connect_until_closed(dlg, s.psd_done, _on_psd_done)

    # ── Live channel-list refresh — traces added/removed in the viewer ───────
    def _refresh_channels(_mode=None):
        labels = _build_trace_labels()
        cur = ch_box.currentText()
        ch_box.blockSignals(True)
        ch_box.clear()
        ch_box.addItems(labels if labels else ["(no data)"])
        idx = ch_box.findText(cur)
        if idx >= 0:
            ch_box.setCurrentIndex(idx)   # keep the user's selection
        ch_box.blockSignals(False)
        if idx < 0 and labels:
            # Previous selection gone — let downstream state follow the combo.
            ch_box.currentIndexChanged.emit(ch_box.currentIndex())
        _update_resolution()

    if s:
        connect_until_closed(dlg, s.traces_changed, _refresh_channels)
        # Viewer lane selection drives the pool — regate output/overlays
        # and refresh the readout whenever it changes.
        connect_until_closed(dlg, s.selection_changed, _on_channel_change)

    # ── Pooled compute — the ONE compute path ─────────────────────────────────
    _batch_abort = [False]
    dlg.finished.connect(lambda _r: _batch_abort.__setitem__(0, True))

    def _compute_pool(matches, disp_id, batch_meta=None):
        """SAC2PSD-style distribution: every trace in *matches* (already
        resolved from the viewer selection / dropdown / array checkbox)
        contributes Welch segments.  The Start/End window is honored —
        each contributing trace is trimmed to it.  Blank/invalid entries
        mean each trace's full extent.  In relative (t=0) alignment the
        window is per-trace offsets — the same signal window brackets
        every event.

        batch_meta ({slot_id: {"mag","color"}}, from Batch PSD): compute
        one PSD PER TRACE instead of pooling, emitting each result as an
        auto-archived, magnitude-colored curve."""
        from ..dsp import slot_id as _slot_id, _mk_cache_key
        # Parse the time window (synced with the dual cursor / typed in).
        win0, win1, w_rel = _parse_win()
        if win0 is not None and win1 <= win0:
            stat_lbl.setText("End time must be after start time.")
            return
        # Drop traces with no overlap with the (per-trace) window
        if win0 is not None:
            def _ovl(t):
                a0, a1 = _trace_win(t, win0, win1, w_rel)
                return (float(t.stats.starttime) < a1
                        and float(t.stats.endtime) > a0)
            matches = [t for t in matches if _ovl(t)]
            if not matches:
                stat_lbl.setText("No matching traces overlap the time window.")
                return

        def _clip(t):
            """Per-trace absolute (t0, t1) actually used."""
            ts, te = float(t.stats.starttime), float(t.stats.endtime)
            if win0 is None:
                return ts, te
            a0, a1 = _trace_win(t, win0, win1, w_rel)
            return max(ts, a0), min(te, a1)

        def _mk_meta(t):
            c0, c1 = _clip(t)
            bm = (batch_meta or {}).get(_slot_id(t), {})
            return {"trace_id": t.id, "mag": bm.get("mag"),
                    "color": bm.get("color", '#7f7f7f'),
                    "t0": c0, "t1": c1, "duration": max(0.0, c1 - c0)}
        fs = matches[0].stats.sampling_rate
        matches = [t for t in matches if t.stats.sampling_rate == fs]
        removed = bool(_st.state.get("remove_response"))
        inv     = _st._inventory[0]

        work_list = None
        d_list    = None
        skipped   = 0
        if removed:
            output = (_st.state.get("resp_output_display")
                      or _st.state.get("resp_output", "VEL"))
        elif resp_cb.isChecked():
            if inv is None:
                stat_lbl.setText("No inventory loaded — fetch a response first, "
                                 "or uncheck 'Remove response' to pass data through as-is.")
                return
            idx    = out_box.currentIndex()
            output = _PSD_OUT_KEYS[idx] if 0 <= idx < len(_PSD_OUT_KEYS) else "VEL"
            # Deconvolve a copy of each epoch's raw trace — viewer untouched.
            work_list = []
            metas     = []
            for t in matches:
                wtr = t.copy()
                raw = _st._raw_trace_data.get(_slot_id(t))
                if raw is not None and len(raw) == len(wtr.data):
                    wtr.data = raw.copy()
                # SAC files often carry an empty/wrong location code — patch it
                # from the inventory the same way process_trace does.
                sel = inv.select(network=wtr.stats.network,
                                 station=wtr.stats.station,
                                 location=wtr.stats.location,
                                 channel=wtr.stats.channel)
                if not (sel.networks and sel.networks[0].stations
                        and sel.networks[0].stations[0].channels):
                    sel2 = inv.select(network=wtr.stats.network,
                                      station=wtr.stats.station,
                                      channel=wtr.stats.channel)
                    if (sel2.networks and sel2.networks[0].stations
                            and sel2.networks[0].stations[0].channels):
                        wtr.stats.location = \
                            sel2.networks[0].stations[0].channels[0].location_code
                if win0 is not None:
                    _a0, _a1 = _trace_win(t, win0, win1, w_rel)
                    wtr.trim(UTCDateTime(_a0), UTCDateTime(_a1))
                    if wtr.stats.npts < 64:
                        skipped += 1
                        continue
                work_list.append(wtr)
                metas.append(_mk_meta(t))
            if not work_list:
                stat_lbl.setText("No data in the time window.")
                return
        else:
            # Pass-through: samples taken AS-IS as the Output quantity in SI
            # units (pre-corrected data), or raw counts if "Counts (raw)".
            idx    = out_box.currentIndex()
            output = _PSD_OUT_KEYS[idx] if 0 <= idx < len(_PSD_OUT_KEYS) else "COUNTS"

        if work_list is None:
            # Cache holds physical values per trace (counts, or Pa/m/s after
            # response removal) — pool whatever epochs are cached.
            cache  = _st.state.get("cache", {})
            d_list = []
            metas  = []
            for t in matches:
                ck = _mk_cache_key(t)
                if ck not in cache:
                    skipped += 1
                    continue
                arr = cache[ck][1].astype(float)
                if win0 is not None:
                    # Slice the cached array to the window by sample index
                    _a0, _a1 = _trace_win(t, win0, win1, w_rel)
                    _ts = float(t.stats.starttime)
                    i0 = max(0, int((_a0 - _ts) * fs))
                    i1 = min(len(arr), int(np.ceil((_a1 - _ts) * fs)))
                    arr = arr[i0:i1]
                    if len(arr) < 64:
                        skipped += 1
                        continue
                d_list.append(arr)
                metas.append(_mk_meta(t))
            if not d_list:
                stat_lbl.setText(
                    f"{disp_id}: no epochs cached yet — scroll to load them first.")
                return

        _clips = [_clip(t) for t in matches]
        t0_all = min(c0 for c0, _c1 in _clips)
        t1_all = max(c1 for _c0, c1 in _clips)
        dur    = sum(max(0.0, c1 - c0) for c0, c1 in _clips)
        ntr    = (len(work_list) if work_list is not None else len(d_list))
        _id    = dlg_id
        removed_eff = removed or work_list is not None or output != "COUNTS"
        _skip_note  = f"  ({skipped} epochs skipped)" if skipped else ""
        # Response removal is ON but some channels have no response in the
        # inventory — the display path leaves those in COUNTS, which would
        # plot on the physical-unit axis.  Say so instead of plotting
        # silently.
        if removed and work_list is None:
            _no_resp = []
            for t in matches:
                try:
                    if inv is None:
                        raise ValueError
                    inv.get_response(t.id, t.stats.starttime)
                except Exception:
                    _no_resp.append(t.id)
            if _no_resp:
                _ids = sorted(set(_no_resp))
                print(f"  [PSD] WARNING: no instrument response for "
                      f"{', '.join(_ids)} — data are raw COUNTS, not "
                      f"{output}")
                # Drop them — mixing counts into a physical-unit PSD is wrong
                _bad = set(_no_resp)
                _keep = [i for i, m in enumerate(metas)
                         if m["trace_id"] not in _bad]
                d_list = [d_list[i] for i in _keep]
                metas  = [metas[i] for i in _keep]
                if not d_list:
                    stat_lbl.setText(
                        f"{disp_id}: no instrument response — data are raw "
                        f"counts; PSD not plotted on a {output} axis.  "
                        f"Load a response or turn response removal off.")
                    return
                _skip_note += (f"  ·  {len(_ids)} channel(s) excluded: "
                               f"no response")
                ntr = len(d_list)

        stat_lbl.setText(
            f"Computing PSD for {disp_id} across {ntr} "
            f"trace{'s' if ntr != 1 else ''}…{_skip_note}")
        compute_btn.setEnabled(False)
        batch_btn.setEnabled(False)
        _is_batch = batch_meta is not None

        def _resp_correct(wtr):
            """Match the display path (dsp.process_trace): infrasound
            channels get sensitivity-only correction (counts → Pa, no
            deconvolution, no pre-filter) when infra_sensitivity_only is
            set; everything else gets full deconvolution.  Raises on
            failure — callers already catch."""
            if (output == "PRESSURE"
                    and _is_infrasound_channel(wtr.stats.channel)
                    and _st.state.get("infra_sensitivity_only", True)):
                resp = inv.get_response(wtr.id, wtr.stats.starttime)
                sens = resp.instrument_sensitivity.value
                if not sens:
                    raise ValueError("overall sensitivity is zero or missing")
                wtr.data = wtr.data.astype(np.float64) / sens
                return
            nyq = wtr.stats.sampling_rate / 2.0
            wtr.remove_response(
                inventory=inv,
                pre_filt=(0.001, 0.002, nyq * 0.8, nyq * 0.9),
                output=("DEF" if output == "PRESSURE" else output),
                water_level=60)

        def _worker():
            s2  = _sigs_ref()
            if _is_batch:
                # One PSD per trace, emitted as it lands — the GUI thread
                # archives each curve with its magnitude color.
                if work_list is not None:
                    pairs = []
                    for wtr, meta in zip(work_list, metas):
                        if _batch_abort[0]:
                            break
                        try:
                            _resp_correct(wtr)
                            pairs.append((wtr.data.astype(float), meta))
                        except Exception as exc:
                            if _DEBUG:
                                print(f"  [PSD] batch remove_response failed "
                                      f"({meta['trace_id']}): {exc}")
                else:
                    pairs = list(zip(d_list, metas))
                total = len(pairs)
                _mags = [m["mag"] for _a, m in pairs if m["mag"] is not None]
                n_ok = 0
                for i, (arr, meta) in enumerate(pairs):
                    if _batch_abort[0]:
                        break
                    result = _compute_psd_data(
                        [arr], fs, output, removed_eff,
                        meta["trace_id"], meta["duration"], _id)
                    result["batch"]   = True
                    result["batch_i"] = i + 1
                    result["batch_n"] = total
                    result["mag"]     = meta["mag"]
                    result["color"]   = meta["color"]
                    result["t0"]      = meta["t0"]
                    result["t1"]      = meta["t1"]
                    result["ntraces"] = 1
                    n_ok += 1
                    if s2:
                        s2.psd_done.emit(result)
                if s2:
                    s2.psd_done.emit({
                        "dlg_id": _id, "batch_done": True, "n": n_ok,
                        "m_lo": min(_mags) if _mags else None,
                        "m_hi": max(_mags) if _mags else None})
                return
            dws = d_list
            if work_list is not None:
                dws = []
                for wtr in work_list:
                    try:
                        _resp_correct(wtr)
                        dws.append(wtr.data.astype(float))
                    except Exception as exc:
                        if _DEBUG:
                            print(f"  [PSD] all-epochs remove_response failed: {exc}")
                if not dws:
                    if s2:
                        s2.psd_done.emit({
                            "dlg_id": _id,
                            "error": "Response removal failed for all epochs."})
                    return
            result = _compute_psd_data(dws, fs, output, removed_eff, disp_id, dur, _id)
            result["t0"] = t0_all
            result["t1"] = t1_all
            result["ntraces"] = len(dws)
            if s2: s2.psd_done.emit(result)

        threading.Thread(target=_worker, daemon=True).start()

    # ── Compute button callback ───────────────────────────────────────────────
    def _compute():
        pool, disp_id, err = _resolve_pool(expand_array=True)
        if err:
            stat_lbl.setText(err)
            return
        _compute_pool(pool, disp_id)

    compute_btn.clicked.connect(_compute)

    # ── Batch PSD: one auto-locked, magnitude-colored curve per trace ─────────
    def _trace_mags(pool):
        """slot_id → magnitude (or None) by matching each trace's time span
        against the loaded origins.  The coloring uses a SINGLE magnitude
        type: candidates are pooled per matched ORID (origin-table mb/ms/ml
        columns plus netmag rows by magtype) and the most prevalent magtype
        wins (ties prefer mb, then ms, then ml).  ORIDs without that type
        stay gray — curves are never colored on a mixed-magnitude scale."""
        db = _st._db[0]
        origins = []
        if db is not None:
            try:
                origins = db.get_origins()
            except Exception as e:
                if _DEBUG:
                    print(f"  [PSD] batch get_origins failed: {e}")
        from ..dsp import slot_id as _slot_id
        # 1) match traces -> origins by time span (span order preserved)
        by_orid = {int(o.get('orid', -1)): o for o in origins}
        trace_orids = {}
        matched = set()
        for t in pool:
            ts, te = float(t.stats.starttime), float(t.stats.endtime)
            hits = [int(o.get('orid', -1)) for o in origins
                    if ts <= float(o.get('time') or 0) <= te]
            trace_orids[_slot_id(t)] = hits
            matched.update(hits)
        # 2) per-ORID magnitude candidates keyed by magtype
        cand = {}
        for od in matched:
            o = by_orid.get(od, {})
            d = {}
            for _mk in ('mb', 'ms', 'ml'):
                _mv = o.get(_mk, -999.0)
                if _mv is not None and _mv != -999.0:
                    d[_mk] = float(_mv)
            if db is not None:
                try:
                    for nm in db.get_netmag_for_origin(od):
                        mt = str(nm.get('magtype', '')).strip().lower()
                        mv = nm.get('magnitude', -999.0)
                        if mt and mt != '-' and mv is not None \
                                and float(mv) != -999.0:
                            d.setdefault(mt, float(mv))  # origin table wins
                except Exception:
                    pass
            cand[od] = d
        # 3) most prevalent magtype (ties prefer mb, ms, ml)
        counts = {}
        for d in cand.values():
            for mt in d:
                counts[mt] = counts.get(mt, 0) + 1
        _pref = {'mb': 0, 'ms': 1, 'ml': 2}
        magtype = None
        if counts:
            magtype = sorted(counts.items(),
                             key=lambda kv: (-kv[1], _pref.get(kv[0], 9),
                                             kv[0]))[0][0]
        # 4) per-trace value: first matched ORID carrying the chosen type
        out = {}
        for sid, hits in trace_orids.items():
            mag = None
            for od in hits:
                if magtype is not None and magtype in cand.get(od, {}):
                    mag = cand[od][magtype]
                    break
            out[sid] = mag
        n_typed = counts.get(magtype, 0) if magtype else 0
        if _DEBUG:
            print(f"  [PSD] batch mags: {len(matched)} orid(s) matched, "
                  f"magtypes {counts} -> coloring by {magtype!r} "
                  f"({n_typed} orid(s))")
        return out, len(matched), n_typed, magtype

    def _batch():
        pool, disp_id, err = _resolve_pool(expand_array=True)
        if err:
            stat_lbl.setText(err)
            return
        if len(pool) < 2:
            stat_lbl.setText(
                "Batch PSD needs 2+ traces in the pool — for a single "
                "trace use Compute PSD.")
            return
        mags, n_orids, n_typed, magtype = _trace_mags(pool)
        if magtype:
            mb_count_lbl.setText(
                f"{magtype}: {n_typed}/{n_orids} ORIDs — "
                "single-type coloring")
        else:
            mb_count_lbl.setText(f"no magnitudes: 0/{n_orids} ORIDs")
        mb_count_lbl.setVisible(True)
        vals = [m for m in mags.values() if m is not None]
        lo = min(vals) if vals else 0.0
        hi = max(vals) if vals else 0.0
        cmap = pg.ColorMap([0.0, 0.5, 1.0],
                           [(59, 76, 192), (160, 160, 160), (180, 4, 38)])
        def _mag_color(m):
            if m is None or hi <= lo:
                return '#7f7f7f'
            return cmap.map((m - lo) / (hi - lo), mode='qcolor').name()
        batch_meta = {sid: {"mag": m, "color": _mag_color(m)}
                      for sid, m in mags.items()}
        if vals:
            stat_lbl.setText(
                f"Batch PSD: {len(pool)} traces · {magtype} {lo:.1f} "
                f"(blue) → {hi:.1f} (red)…")
        else:
            stat_lbl.setText(
                f"Batch PSD: {len(pool)} traces (no origin magnitudes "
                "matched — all gray)…")
        _batch_abort[0] = False
        _compute_pool(pool, disp_id, batch_meta=batch_meta)

    batch_btn.clicked.connect(_batch)

    # Register for dual-cursor time sync (same mechanism as FK/Trend)
    _psd_updater = (t0_entry, t1_entry)
    _st._fk_time_updaters.append(_psd_updater)
    dlg.finished.connect(lambda _: _st._fk_time_updaters.remove(_psd_updater)
                         if _psd_updater in _st._fk_time_updaters else None)

    # Pre-populate from dual cursor if active
    if _st._dual_region[0] is not None:
        _dc0, _dc1 = _st._dual_region[0].getRegion()
        if _st.state.get("_align_mode") == "relative":
            t0_entry.setText(f"{_dc0:.2f}")
            t1_entry.setText(f"{_dc1:.2f}")
        else:
            t0_entry.setText(str(UTCDateTime(_dc0))[:19])
            t1_entry.setText(str(UTCDateTime(_dc1))[:19])

    # Set output type and noise overlays based on the initially selected channel
    _on_channel_change()

    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
