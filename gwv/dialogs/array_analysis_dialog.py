# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/array_analysis_dialog.py — Infrasound array analysis dialog.

Panels (left, x-linked):
  1. Trace Velocity vs Frequency  (narrowband FK sweep scatter)
  2. Coherence eigenvalues vs Frequency  (CSDM line plot)
  3. Semblance vs Time  (Neidell-Taner, 0-1)
  4. Waveforms  (stacked array element traces)

Right panel:
  Rose diagram — azimuthal power profile in polar coordinates
  (rendered as filled polygon on a cartesian PlotWidget)

Bottom:
  Animation controls, results readout, Accept BAZ button.

Launched from Analyze menu.
"""

import numpy as np
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QWidget, QDoubleSpinBox, QFrame, QCheckBox,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt, QTimer
import pyqtgraph as pg

from .. import state as _st
from .. import theme
from ..constants import DEBUG_LEVEL as _DL
from ..dsp import (
    _compute_fk, _csdm_eigenvalues,
    _compute_semblance, _azimuthal_power, _is_infrasound_channel,
    display_decimate,
)


# ── Find infrasound array groups ─────────────────────────────────────────────

def _prep_filtered(data, sr, fmin, fmax):
    """Detrend, 5% cosine taper, zero-phase Butterworth (order 4).

    Bandpass fmin-fmax; if fmax is at/above Nyquist, high-pass at fmin
    instead of silently skipping the filter.  Used by both the display
    and semblance paths so they see identical data.
    """
    from scipy.signal import butter, sosfiltfilt, detrend
    d = detrend(np.asarray(data, dtype=np.float64))
    n = len(d)
    ntap = max(1, int(n * 0.05))
    tap = 0.5 - 0.5 * np.cos(np.pi * np.arange(ntap) / ntap)
    d[:ntap] *= tap
    d[-ntap:] *= tap[::-1]
    nyq = sr / 2.0
    if fmin < fmax < nyq:
        sos = butter(4, [fmin / nyq, fmax / nyq], btype='band', output='sos')
    else:
        sos = butter(4, fmin / nyq, btype='highpass', output='sos')
    try:
        return sosfiltfilt(sos, d)
    except ValueError:
        return d  # too short for the filter padlen


def _find_infra_arrays():
    """
    Discover infrasound arrays from loaded traces + site table metadata.

    Returns list of dicts:
      {'refsta': str, 'traces': [Trace, ...], 'label': str}
    Only includes groups with >= 2 elements that have BDF-type channels
    and SAC coordinates.
    """
    unique = _st.state.get("unique_traces", [])
    if not unique:
        return []

    # Filter to infrasound channels only
    infra_traces = [tr for tr in unique
                    if _is_infrasound_channel(tr.stats.channel)]
    if not infra_traces:
        return []

    # Try site table refsta grouping first
    db = _st._db[0]
    sta_to_refsta = {}
    if db is not None:
        try:
            all_sites = db.get_all_sites()
            for s in all_sites:
                s_sta = (s.get('sta') or '').strip()
                s_ref = (s.get('refsta') or '').strip()
                if s_sta and s_ref and s_ref not in ('-', s_sta):
                    sta_to_refsta[s_sta] = s_ref
        except Exception:
            pass

    def _has_coords(tr):
        try:
            _ = tr.stats.sac["stla"], tr.stats.sac["stlo"]
            return True
        except (AttributeError, KeyError):
            return False

    # Group by refsta
    refsta_groups = {}
    standalone = []
    for tr in infra_traces:
        ref = sta_to_refsta.get(tr.stats.station)
        if ref:
            grp = refsta_groups.setdefault(ref, [])
            # Deduplicate: one trace per station
            if not any(t.stats.station == tr.stats.station for t in grp):
                grp.append(tr)
        else:
            standalone.append(tr)

    # If no site table grouping, try grouping standalone traces by
    # network + band code proximity (common for SAC-loaded IMS arrays)
    if not refsta_groups and len(standalone) >= 2:
        from collections import defaultdict
        by_net_band = defaultdict(list)
        for tr in standalone:
            if _has_coords(tr):
                key = (tr.stats.network, tr.stats.channel[:2])
                by_net_band[key].append(tr)
        for key, trs in by_net_band.items():
            if len(trs) >= 2:
                # Use first station as pseudo-refsta
                refsta_groups[trs[0].stats.station] = trs

    # Build result — only groups with 2+ elements having coords
    result = []
    for refsta, trs in refsta_groups.items():
        coord_trs = [tr for tr in trs if _has_coords(tr)]
        if len(coord_trs) < 2:
            continue
        stas = [tr.stats.station for tr in coord_trs]
        label = f"{refsta} ({len(coord_trs)} elem: {', '.join(stas[:4])}{'...' if len(stas) > 4 else ''})"
        result.append({
            'refsta': refsta,
            'traces': coord_trs,
            'label': label,
        })

    return result


# ── Rose diagram helpers ─────────────────────────────────────────────────────

def _draw_rose_background(pw):
    """Draw concentric circles and radial lines on the rose diagram PlotWidget."""
    pw.clear()
    pw.setAspectLocked(True)

    # Concentric circles at 0.25, 0.5, 0.75, 1.0
    theta = np.linspace(0, 2 * np.pi, 361)
    ring_pen = pg.mkPen(theme.get('ROSE_GRID_PEN'), width=0.8)
    for r in (0.25, 0.5, 0.75, 1.0):
        pw.plot(r * np.sin(theta), r * np.cos(theta), pen=ring_pen)

    # Radial lines every 30 degrees
    for az_deg in range(0, 360, 30):
        az_rad = np.radians(az_deg)
        pw.plot([0, 1.1 * np.sin(az_rad)], [0, 1.1 * np.cos(az_rad)],
                pen=ring_pen)

    # Cardinal labels
    for lbl, x, y in [('N', 0, 1.2), ('E', 1.2, 0),
                       ('S', 0, -1.2), ('W', -1.2, 0)]:
        txt = pg.TextItem(lbl, color=theme.get('ROSE_CARDINAL_TEXT'),
                          anchor=(0.5, 0.5))
        txt.setPos(x, y)
        pw.addItem(txt)

    pw.setXRange(-1.4, 1.4, padding=0)
    pw.setYRange(-1.4, 1.4, padding=0)


def _plot_rose_data(pw, azimuths_deg, power):
    """Plot azimuthal power as a filled polygon on the rose PlotWidget."""
    if power is None or len(power) == 0:
        return

    # Normalize to max = 1.0
    pmax = power.max()
    if pmax > 0:
        pnorm = power / pmax
    else:
        pnorm = power

    az_rad = np.radians(azimuths_deg)
    x = pnorm * np.sin(az_rad)
    y = pnorm * np.cos(az_rad)

    # Close the polygon
    x = np.append(x, x[0])
    y = np.append(y, y[0])

    fill = pg.PlotCurveItem(x, y,
                            pen=pg.mkPen(theme.get('ROSE_FILL_LINE'), width=1.5),
                            fillLevel=0,
                            brush=pg.mkBrush(*theme.rgba('ROSE_FILL_BRUSH')))
    pw.addItem(fill)


# ── Main dialog ──────────────────────────────────────────────────────────────

MAX_DISPLAY = 5000

def array_analysis_dialog():
    """Open the infrasound array analysis dialog."""
    pw = _st.state.get("canvas")
    parent = _st.main_window[0]

    arrays = _find_infra_arrays()
    if not arrays:
        from ..plot.canvas import set_status
        set_status("Array Analysis requires >= 2 infrasound elements "
                   "with coordinates (BDF/BDO channels).")
        return

    # Get time window from dual cursor or view
    if _st._dual_region[0] is not None:
        vt0, vt1 = _st._dual_region[0].getRegion()
    elif pw is not None:
        vt0, vt1 = pw.viewRange()[0]
    else:
        tr0 = arrays[0]['traces'][0]
        vt0, vt1 = float(tr0.stats.starttime), float(tr0.stats.endtime)

    # ── Build dialog ─────────────────────────────────────────────────────────
    dlg = QDialog(parent)
    dlg.setWindowTitle("Array Analysis — Infrasound")
    from ..plot.export import install_capture
    install_capture(dlg, "array_analysis")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    dlg.resize(1300, 750)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_WINDOW')}; color:{theme.get('FG_TEXT')};")

    if not hasattr(_st, '_array_analysis_windows'):
        _st._array_analysis_windows = []
    _st._array_analysis_windows.append(dlg)

    _anim_timer = QTimer()
    _anim_timer.setInterval(50)   # 20 fps

    def _cleanup(code=None):
        _anim_timer.stop()
        if dlg in _st._array_analysis_windows:
            _st._array_analysis_windows.remove(dlg)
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

    # ── Top controls ─────────────────────────────────────────────────────────
    top_row = QWidget()
    top_row.setStyleSheet("background:transparent;")
    top_lay = QHBoxLayout(top_row)
    top_lay.setContentsMargins(0, 0, 0, 0)
    top_lay.setSpacing(8)

    top_lay.addWidget(_lbl("Array:", font=bold))
    array_combo = QComboBox()
    array_combo.setFont(mono)
    array_combo.setStyleSheet(
        f"QComboBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px 6px;}}"
        f"QComboBox QAbstractItemView{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};}}")
    for arr in arrays:
        array_combo.addItem(arr['label'], userData=arr)
    array_combo.setToolTip(
        "Loaded infrasound array to analyze.  Elements are grouped by\n"
        "their sitechan reference station (refsta).")
    top_lay.addWidget(array_combo)

    top_lay.addWidget(_lbl("Window:"))
    t0_spin = QDoubleSpinBox()
    t1_spin = QDoubleSpinBox()
    for sp in (t0_spin, t1_spin):
        sp.setRange(-1e12, 1e12); sp.setDecimals(1); sp.setSingleStep(0.5)
        sp.setStyleSheet(
            f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px;}}")
        sp.setFont(small); sp.setFixedWidth(80)
    t0_spin.setValue(vt0)
    t1_spin.setValue(vt1)
    _win_tip = ("Analysis window (epoch seconds).  Defaults to the visible\n"
                "canvas extent; the dual time-window cursor (D key) also\n"
                "sets it on Compute.")
    t0_spin.setToolTip(_win_tip)
    t1_spin.setToolTip(_win_tip)
    top_lay.addWidget(t0_spin)
    top_lay.addWidget(_lbl("to"))
    top_lay.addWidget(t1_spin)

    filter_cb = QCheckBox("Apply filter")
    filter_cb.setToolTip(
        "Apply the canvas bandpass (zero-phase Butterworth) to each\n"
        "element before analysis.  Uncheck to analyze raw counts.")
    filter_cb.setChecked(True)
    filter_cb.setStyleSheet(
        f"QCheckBox{{color:{theme.get('FG_DIM')}; background:transparent;}}")
    filter_cb.setFont(small)
    top_lay.addWidget(filter_cb)

    compute_btn = QPushButton("Compute")
    compute_btn.setToolTip(
        "Run the full analysis: Bartlett FK (fixed grid smax 4.0, ds 0.05\n"
        "s/km), CSDM coherence eigenvalues, sliding-window trace velocity\n"
        "and semblance, and azimuthal power.  Window length adapts to the\n"
        "selection; nothing is saved until Accept BAZ.")
    compute_btn.setFont(bold)
    compute_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')};"
        f"color:{theme.fg_for('ACCENT')};border:none;padding:5px 14px;")
    top_lay.addWidget(compute_btn)
    top_lay.addStretch()
    outer.addWidget(top_row)

    # ── Panel visibility toggles ─────────────────────────────────────────────
    toggle_row = QWidget()
    toggle_row.setStyleSheet("background:transparent;")
    toggle_lay = QHBoxLayout(toggle_row)
    toggle_lay.setContentsMargins(0, 0, 0, 0)
    toggle_lay.setSpacing(4)
    toggle_lay.addWidget(_lbl("Show:", font=small))

    _panel_names = ["Coherence", "Velocity", "Semblance", "Waveforms"]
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

    # ── Main content: left panels + right rose diagram ───────────────────────
    content = QWidget()
    content.setStyleSheet("background:transparent;")
    content_lay = QHBoxLayout(content)
    content_lay.setContentsMargins(0, 0, 0, 0)
    content_lay.setSpacing(6)

    # Left panel: 4 stacked plots
    left_widget = QWidget()
    left_widget.setStyleSheet("background:transparent;")
    left_lay = QVBoxLayout(left_widget)
    left_lay.setContentsMargins(0, 0, 0, 0)
    left_lay.setSpacing(2)

    plot_coh  = pg.PlotWidget(title="Coherence Eigenvalues vs Frequency")
    _da_vel = pg.DateAxisItem(orientation='bottom'); _da_vel.utcOffset = 0
    plot_vel  = pg.PlotWidget(title="Trace Velocity vs Time",
                              axisItems={'bottom': _da_vel})
    _da_sem = pg.DateAxisItem(orientation='bottom'); _da_sem.utcOffset = 0
    plot_sem  = pg.PlotWidget(title="Semblance vs Time",
                              axisItems={'bottom': _da_sem})
    _da_wav = pg.DateAxisItem(orientation='bottom'); _da_wav.utcOffset = 0
    plot_wave = pg.PlotWidget(title="Waveforms",
                              axisItems={'bottom': _da_wav})
    _left_plots = [plot_coh, plot_vel, plot_sem, plot_wave]

    for ap in _left_plots:
        ap.setBackground(theme.get('BG_CANVAS'))
        ap.showGrid(x=True, y=True, alpha=0.2)
        ap.getAxis('bottom').setStyle(tickFont=QFont("Arial", 8))
        ap.getAxis('left').setStyle(tickFont=QFont("Arial", 8))
        left_lay.addWidget(ap)

    plot_sem.setYRange(0, 1, padding=0.05)

    # Link x-axes: vel, sem, wave all share time axis
    plot_vel.setXLink(plot_sem)
    plot_wave.setXLink(plot_sem)

    # Wire toggle buttons
    def _equalize_panels():
        for ap in _left_plots:
            sp = ap.sizePolicy()
            sp.setVerticalStretch(1 if ap.isVisible() else 0)
            ap.setSizePolicy(sp)
        left_widget.updateGeometry()

    def _make_toggle(idx):
        def _toggled(checked):
            _left_plots[idx].setVisible(checked)
            _panel_toggles[idx].setStyleSheet(_toggle_on if checked else _toggle_off)
            _equalize_panels()
        return _toggled

    for i, tb in enumerate(_panel_toggles):
        tb.toggled.connect(_make_toggle(i))

    for ap in _left_plots:
        sp = ap.sizePolicy()
        sp.setVerticalStretch(1)
        ap.setSizePolicy(sp)

    content_lay.addWidget(left_widget, stretch=2)

    # Right panel: Rose diagram
    rose_pw = pg.PlotWidget(title="Azimuthal Power")
    rose_pw.setBackground(theme.get('BG_CANVAS'))
    rose_pw.setAspectLocked(True)
    rose_pw.setFixedWidth(320)
    rose_pw.hideAxis('bottom')
    rose_pw.hideAxis('left')
    _draw_rose_background(rose_pw)
    content_lay.addWidget(rose_pw)

    outer.addWidget(content, stretch=1)

    # ── Animation controls ───────────────────────────────────────────────────
    ctrl_row = QWidget()
    ctrl_row.setStyleSheet("background:transparent;")
    ctrl_lay = QHBoxLayout(ctrl_row)
    ctrl_lay.setContentsMargins(0, 0, 0, 0)
    ctrl_lay.setSpacing(8)

    play_btn = QPushButton("Play")
    play_btn.setToolTip(
        "Animate a sliding analysis window through the selection —\n"
        "the rose diagram and readouts update per frame (uses the\n"
        "pre-computed time-varying FK).")
    play_btn.setFont(bold)
    play_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')};"
        f"color:{theme.fg_for('SUCCESS')};border:none;padding:5px 14px;")
    ctrl_lay.addWidget(play_btn)

    stop_btn = QPushButton("Stop")
    stop_btn.setFont(mono)
    stop_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:5px 14px;")
    ctrl_lay.addWidget(stop_btn)

    ctrl_lay.addWidget(_lbl("Speed:"))
    speed_combo = QComboBox()
    speed_combo.setFont(small)
    speed_combo.setStyleSheet(
        f"QComboBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px 6px;}}"
        f"QComboBox QAbstractItemView{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};}}")
    for label, val in [("0.1x", 0.1), ("0.5x", 0.5), ("1x", 1.0),
                       ("5x", 5.0), ("10x", 10.0), ("50x", 50.0)]:
        speed_combo.addItem(label, userData=val)
    speed_combo.setCurrentIndex(2)
    speed_combo.setToolTip("Playback speed relative to real time.")
    ctrl_lay.addWidget(speed_combo)

    ctrl_lay.addWidget(_lbl("Window:"))
    win_spin = QDoubleSpinBox()
    win_spin.setRange(0.5, 3600.0); win_spin.setValue(30.0)
    win_spin.setSingleStep(5.0); win_spin.setDecimals(0)
    win_spin.setSuffix(" s")
    win_spin.setStyleSheet(
        f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:2px;}}")
    win_spin.setFont(small); win_spin.setFixedWidth(90)
    win_spin.setToolTip(
        "Sliding-window length for the trace-velocity and semblance time\n"
        "series (capped at half the selection).  Step is window/5.")
    ctrl_lay.addWidget(win_spin)

    loop_cb = QCheckBox("Loop")
    loop_cb.setToolTip("Restart the animation when it reaches the end.")
    loop_cb.setChecked(True)
    loop_cb.setStyleSheet(
        f"QCheckBox{{color:{theme.get('FG_DIM')}; background:transparent;}}")
    loop_cb.setFont(small)
    ctrl_lay.addWidget(loop_cb)

    ctrl_lay.addStretch()
    outer.addWidget(ctrl_row)

    # ── Results + Accept BAZ ─────────────────────────────────────────────────
    sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color:{theme.get('BORDER')};"); outer.addWidget(sep)

    result_row = QWidget()
    result_row.setStyleSheet("background:transparent;")
    result_lay = QHBoxLayout(result_row)
    result_lay.setContentsMargins(0, 0, 0, 0)
    result_lay.setSpacing(12)

    res_lbl = QLabel("Click Compute to analyze.")
    res_lbl.setFont(QFont("Arial", 12))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:transparent;")
    result_lay.addWidget(res_lbl, stretch=1)
    outer.addWidget(result_row)

    # Accept row
    baz_row = QWidget()
    baz_row.setStyleSheet("background:transparent;")
    baz_lay = QHBoxLayout(baz_row)
    baz_lay.setContentsMargins(0, 0, 0, 0)
    baz_lay.setSpacing(8)

    accept_btn = QPushButton("Accept BAZ")
    accept_btn.setToolTip(
        "Write the full-window FK result as a new arrival on the array\n"
        "reference station (azimuth, slowness, SNR; auth GWV_ARRAY),\n"
        "timed at the window center.")
    accept_btn.setFont(bold)
    accept_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')};"
        f"color:{theme.fg_for('SUCCESS')};border:none;padding:5px 14px;")
    accept_btn.setEnabled(False)
    baz_lay.addWidget(accept_btn)

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};border:none;padding:5px 14px;")
    close_btn.clicked.connect(dlg.close)
    baz_lay.addWidget(close_btn)

    baz_lay.addStretch()
    outer.addWidget(baz_row)

    # ── Internal state ───────────────────────────────────────────────────────
    _data = {
        't_arr': None,         # time array for waveforms (epoch)
        'traces_data': None,   # list of (t, d) per element
        'sr': 0.0,
        'baz_deg': None,
        'slow': None,
        'speed_ms': None,
        'snr': None,
        'fk_result': None,
        'frame': 0,
        'playing': False,
        'n_elem': 0,
    }

    # Sliding window regions and cursor lines on time-axis panels (semblance, waveforms)
    _time_panels = [plot_vel, plot_sem, plot_wave]
    _win_regions = []
    for panel in _time_panels:
        reg = pg.LinearRegionItem(
            values=(0, 1), movable=False,
            brush=pg.mkBrush(*theme.rgba('ANIM_REGION_BRUSH')),
        )
        for ln in reg.lines:
            ln.setPen(pg.mkPen(*theme.rgba('ANIM_REGION_PEN')))
        reg.setZValue(10)
        reg.setVisible(False)
        panel.addItem(reg)
        _win_regions.append(reg)

    _cursor_lines = []
    for panel in _time_panels:
        cl = pg.InfiniteLine(pos=0, angle=90, movable=False,
                             pen=pg.mkPen(theme.get('CURSOR_CROSSHAIR'),
                                          width=1.5))
        cl.setZValue(15)
        cl.setVisible(False)
        panel.addItem(cl)
        _cursor_lines.append(cl)

    # ── Compute ──────────────────────────────────────────────────────────────
    def _compute():
        _anim_timer.stop()
        _data['playing'] = False
        play_btn.setText("Play")

        # Sync window spinboxes from dual cursor if active
        if _st._dual_region[0] is not None:
            _dc0, _dc1 = _st._dual_region[0].getRegion()
            t0_spin.setValue(_dc0)
            t1_spin.setValue(_dc1)

        idx = array_combo.currentIndex()
        if idx < 0:
            return
        arr = array_combo.currentData()
        traces = arr['traces']
        refsta = arr['refsta']

        t0 = t0_spin.value()
        t1 = t1_spin.value()
        if t1 <= t0:
            res_lbl.setText("Invalid window: end must be after start.")
            return

        n_elem = len(traces)
        _data['n_elem'] = n_elem

        # Get filter settings
        fmin = _st.state.get("freqmin", 0.5)
        fmax = _st.state.get("freqmax", 5.0)
        if fmin <= 0:
            fmin = 0.5
        if fmax <= fmin:
            fmax = 5.0

        sr = float(traces[0].stats.sampling_rate)
        _data['sr'] = sr

        # Optionally filter traces for display
        traces_data = []
        for tr in traces:
            t_arr = tr.times("timestamp").astype(np.float64)
            d = tr.data.astype(np.float64)
            if len(d) != len(t_arr):
                n = min(len(t_arr), len(d))
                t_arr, d = t_arr[:n], d[:n]
            mask = (t_arr >= t0) & (t_arr <= t1)
            if mask.sum() < 10:
                res_lbl.setText(f"Element {tr.stats.station}: window too short.")
                return
            tw = t_arr[mask]
            dw = d[mask].copy()
            dw -= dw.mean()

            if filter_cb.isChecked() and 0 < fmin < sr / 2:
                dw = _prep_filtered(dw, sr, fmin, fmax)

            traces_data.append((tw, dw))

        _data['traces_data'] = traces_data
        _data['t_arr'] = traces_data[0][0]
        _data['sr'] = sr

        # Adaptive parameters based on window duration and sample rate
        duration = t1 - t0
        n_samples = int(duration * sr)

        # Semblance: use the UI window spin value, step = window/5
        _sem_win = min(win_spin.value(), duration / 2.0)
        _sem_step = max(_sem_win / 5.0, 1.0 / sr)

        # Narrowband FK: more bands for wider freq ranges
        _freq_range = fmax - fmin
        _n_bands = max(40, min(100, int(_freq_range / 0.02)))

        # CSDM: nperseg scales with sample rate
        _nperseg = min(n_samples // 4, max(256, int(sr * 10)))

        if _DL >= 1:
            print(f"  [ARRAY] adaptive params: dur={duration:.0f}s sr={sr} "
                  f"sem_win={_sem_win:.1f}s sem_step={_sem_step:.2f}s "
                  f"n_bands={_n_bands} nperseg={_nperseg}")

        # ── 1. Main FK analysis ──────────────────────────────────────────────
        res_lbl.setText("Computing FK beamforming...")
        dlg.repaint()

        smax = 4.0   # s/km — typical for infrasound
        ds = 0.05
        fk_result = _compute_fk(traces, t0, t1, fmin, fmax, smax, ds,
                                method="bartlett")
        if fk_result is None:
            res_lbl.setText("FK computation failed — check data and coordinates.")
            return

        _data['fk_result'] = fk_result
        _data['baz_deg'] = fk_result['baz_deg']
        _data['slow'] = fk_result['slow']
        _data['speed_ms'] = fk_result['speed']
        _data['snr'] = fk_result['snr']

        # ── 2. Trace velocity vs time (sliding-window FK) ────────────────────
        res_lbl.setText("Computing trace velocity vs time...")
        dlg.repaint()

        _vel_win = _sem_win   # same window as semblance
        _vel_step = _sem_step
        _n_vel = max(1, int((duration - _vel_win) / _vel_step) + 1)
        _n_vel = min(_n_vel, 2000)
        _vel_step = max(_vel_step, (duration - _vel_win) / max(_n_vel - 1, 1))
        vel_times = np.empty(_n_vel)
        vel_values = np.empty(_n_vel)
        vel_bazs = np.empty(_n_vel)
        vel_pows = np.empty(_n_vel)
        _coarse_ds = max(ds, 0.1)
        for _vi in range(_n_vel):
            _vt0 = t0 + _vi * _vel_step
            _vt1 = _vt0 + _vel_win
            if _vt1 > t1:
                _vt1 = t1
            vel_times[_vi] = (_vt0 + _vt1) / 2.0
            try:
                _vfk = _compute_fk(traces, _vt0, _vt1, fmin, fmax,
                                   smax, _coarse_ds, method="bartlett")
                if _vfk is not None:
                    vel_values[_vi] = _vfk['speed']
                    vel_bazs[_vi] = _vfk['baz_deg']
                    vel_pows[_vi] = _vfk['snr']
                else:
                    vel_values[_vi] = np.nan
                    vel_bazs[_vi] = np.nan
                    vel_pows[_vi] = 0.0
            except Exception:
                vel_values[_vi] = np.nan
                vel_bazs[_vi] = np.nan
                vel_pows[_vi] = 0.0
            if _vi % 20 == 0:
                res_lbl.setText(f"Trace velocity: {_vi+1}/{_n_vel}...")
                dlg.repaint()

        # ── 3. CSDM eigenvalues ──────────────────────────────────────────────
        res_lbl.setText("Computing CSDM eigenvalues...")
        dlg.repaint()

        csdm_freqs, eigvals_mat = _csdm_eigenvalues(traces, None, t0, t1,
                                                      nperseg=_nperseg)

        # ── 4. Semblance ─────────────────────────────────────────────────────
        res_lbl.setText("Computing semblance...")
        dlg.repaint()

        # Semblance is a time-domain amplitude comparison — unlike FK/CSDM
        # it has no frequency-band restriction of its own, so out-of-band
        # noise (microbaroms, wind) and element sensitivity differences
        # destroy it on raw counts.  Honor the Apply-filter checkbox here
        # too (it already gated the display data above).
        sem_traces = traces
        if filter_cb.isChecked() and 0 < fmin < sr / 2:
            sem_traces = []
            for tr in traces:
                trc = tr.copy()
                trc.data = _prep_filtered(trc.data, sr, fmin, fmax)
                sem_traces.append(trc)

        sem_t, sem_v = _compute_semblance(
            sem_traces, None, t0, t1,
            baz=fk_result['baz_deg'],
            slowness=fk_result['slow'],
            win_sec=_sem_win,
            step_sec=_sem_step,
        )

        # ── 5. Azimuthal power (full window) ─────────────────────────────────
        az_deg, az_pow = _azimuthal_power(fk_result['power'], fk_result['s_vals'])

        # ── 6. Pre-compute time-varying FK for animation ─────────────────────
        # Run coarse FK in sliding windows so animation doesn't need per-frame FK
        res_lbl.setText("Pre-computing time-varying FK for animation...")
        dlg.repaint()

        _anim_win = max(30.0, (t1 - t0) / 20.0)
        _anim_step = max(5.0, (t1 - t0) / 100.0)
        _n_anim_steps = max(1, int((t1 - t0 - _anim_win) / _anim_step) + 1)
        _anim_az_list = []    # list of (t_center, az_deg, az_pow, peak_baz)
        _coarse_smax = smax
        _coarse_ds = max(ds, 0.1)  # coarser grid for speed
        for _ai in range(_n_anim_steps):
            _at0 = t0 + _ai * _anim_step
            _at1 = _at0 + _anim_win
            if _at1 > t1:
                _at1 = t1
            _tc = (_at0 + _at1) / 2.0
            try:
                _afk = _compute_fk(traces, _at0, _at1, fmin, fmax,
                                   _coarse_smax, _coarse_ds, method="bartlett")
                if _afk is not None:
                    _a_az, _a_pow = _azimuthal_power(_afk['power'], _afk['s_vals'])
                    _anim_az_list.append((_tc, _a_az, _a_pow, _afk['baz_deg']))
            except Exception:
                pass
            if _ai % 10 == 0:
                res_lbl.setText(f"Pre-computing FK: {_ai+1}/{_n_anim_steps}...")
                dlg.repaint()

        _data['anim_az_list'] = _anim_az_list

        # ── Plot everything ──────────────────────────────────────────────────
        # Clear and re-add overlay items
        for panel in _left_plots:
            panel.clear()
        for i, panel in enumerate(_time_panels):
            panel.addItem(_win_regions[i])
            panel.addItem(_cursor_lines[i])

        # Panel 2 (time axis): Trace Velocity vs Time
        _v_valid = np.isfinite(vel_values)
        if _v_valid.any():
            plot_vel.plot(vel_times[_v_valid], vel_values[_v_valid],
                          pen=pg.mkPen(theme.get('TRACE_VEL_LINE'), width=1.5))
            plot_vel.setLabel('left', 'Trace Velocity (m/s)')

            # Reference lines for typical infrasound speeds
            _velref = theme.get('VELREF_LINE')
            for v_ref, clr in [(280, _velref), (340, _velref), (450, _velref)]:
                ref_line = pg.InfiniteLine(
                    pos=v_ref, angle=0, pen=pg.mkPen(clr, width=0.8,
                    style=Qt.PenStyle.DashLine))
                plot_vel.addItem(ref_line)

            # Auto-range y from strong measurements
            _vv = vel_values[_v_valid]
            _q1, _q3 = np.percentile(_vv, [10, 90])
            _spread = max(_q3 - _q1, 30)
            plot_vel.setYRange(_q1 - _spread * 0.3, _q3 + _spread * 0.3,
                               padding=0.05)

        # Panel 2: Coherence eigenvalues
        if csdm_freqs is not None and eigvals_mat is not None:
            colors = theme.array_trace_palette()
            n_eig = min(eigvals_mat.shape[1], len(colors))
            for ei in range(n_eig):
                ev = eigvals_mat[:, ei]
                # Normalize each eigenvalue by total power at that frequency
                total = eigvals_mat.sum(axis=1)
                ev_norm = ev / np.maximum(total, 1e-30)
                plot_coh.plot(csdm_freqs, ev_norm,
                              pen=pg.mkPen(colors[ei], width=1.5),
                              name=f'EV{ei+1}')
            plot_coh.setLabel('bottom', 'Frequency (Hz)')
            plot_coh.setLabel('left', 'Normalized Eigenvalue')
            plot_coh.setYRange(0, 1, padding=0.05)
            plot_coh.setXRange(fmin, fmax, padding=0.05)

        # Panel 3: Semblance vs Time
        if sem_t is not None and sem_v is not None:
            plot_sem.plot(sem_t, sem_v,
                          pen=pg.mkPen(theme.get('SEMBLANCE_LINE'), width=1.5))
            plot_sem.setLabel('bottom', 'Time (epoch)')
            plot_sem.setLabel('left', 'Semblance')
            plot_sem.setYRange(0, 1, padding=0.05)

        # Panel 4: Waveforms (stacked)
        wave_colors = theme.array_trace_palette()
        for ei, (tw, dw) in enumerate(traces_data):
            # Normalize each element
            peak = np.abs(dw).max()
            if peak > 0:
                dw_norm = dw / peak
            else:
                dw_norm = dw

            # Decimate for display
            t_dec, d_dec = display_decimate(tw, dw_norm.astype(np.float32),
                                            max_pts=MAX_DISPLAY)

            # Stack with offset
            offset = ei * 2.0
            color = wave_colors[ei % len(wave_colors)]
            plot_wave.plot(t_dec, d_dec + offset,
                           pen=pg.mkPen(color, width=1.0))

            # Station label
            txt = pg.TextItem(traces[ei].stats.station, color=color,
                              anchor=(1.0, 0.5))
            txt.setPos(float(tw[0]), offset)
            plot_wave.addItem(txt)

        plot_wave.setLabel('bottom', 'Time (epoch)')
        plot_wave.setLabel('left', 'Element')

        # Set time range on semblance and waveforms
        plot_sem.setXRange(t0, t1, padding=0.02)

        # Rose diagram
        _draw_rose_background(rose_pw)
        _plot_rose_data(rose_pw, az_deg, az_pow)

        # Mark peak BAZ on rose
        baz_rad = np.radians(fk_result['baz_deg'])
        rose_pw.plot([0, 1.1 * np.sin(baz_rad)], [0, 1.1 * np.cos(baz_rad)],
                     pen=pg.mkPen(theme.get('BAZ_MARKER'), width=2.5))
        baz_txt = pg.TextItem(f"{fk_result['baz_deg']:.1f}°",
                              color=theme.get('BAZ_MARKER'),
                              anchor=(0.5, 0.5))
        baz_txt.setPos(1.3 * np.sin(baz_rad), 1.3 * np.cos(baz_rad))
        rose_pw.addItem(baz_txt)

        # Hide animation elements
        for reg in _win_regions:
            reg.setVisible(False)
        for cl in _cursor_lines:
            cl.setVisible(False)

        # Update results
        accept_btn.setEnabled(True)
        _data['frame'] = 0

        mean_sem = float(np.mean(sem_v)) if sem_v is not None else 0.0
        res_lbl.setText(
            f"BAZ: {fk_result['baz_deg']:.1f}°    "
            f"Vel: {fk_result['speed']:.0f} m/s    "
            f"Slow: {fk_result['slow']:.4f} s/km    "
            f"SNR: {fk_result['snr']:.1f}    "
            f"Mean Semblance: {mean_sem:.3f}    "
            f"({n_elem} elements)"
        )

        if _DL >= 1:
            print(f"  [ARRAY] {refsta} BAZ={fk_result['baz_deg']:.1f}° "
                  f"Vel={fk_result['speed']:.0f} m/s "
                  f"Slow={fk_result['slow']:.4f} s/km "
                  f"SNR={fk_result['snr']:.1f}")

    compute_btn.clicked.connect(_compute)

    # ── Animation ────────────────────────────────────────────────────────────
    def _animate():
        t_arr = _data.get('t_arr')
        traces_data = _data.get('traces_data')
        fk_result = _data.get('fk_result')
        sr = _data.get('sr', 1.0)
        if t_arr is None or traces_data is None or fk_result is None:
            return

        frame = _data['frame']
        if frame >= len(t_arr):
            if loop_cb.isChecked():
                _data['frame'] = 0
                return
            else:
                _anim_timer.stop()
                _data['playing'] = False
                play_btn.setText("Play")
                return

        speed = speed_combo.currentData() or 1.0
        win_sec = win_spin.value()

        t_now = t_arr[frame]
        t_win_start = t_now - win_sec

        # Update sliding window region on time panels
        for reg in _win_regions:
            reg.setRegion((t_win_start, t_now))
            reg.setVisible(True)
        for cl in _cursor_lines:
            cl.setPos(t_now)
            cl.setVisible(True)

        # Update rose diagram from pre-computed data (no per-frame FK)
        anim_az_list = _data.get('anim_az_list', [])
        if anim_az_list:
            # Find nearest pre-computed window to current time
            _best_idx = 0
            _best_dt = abs(anim_az_list[0][0] - t_now)
            for _idx, (_tc, _, _, _) in enumerate(anim_az_list):
                _dt = abs(_tc - t_now)
                if _dt < _best_dt:
                    _best_dt = _dt
                    _best_idx = _idx
            _, _az_d, _az_p, _pbaz = anim_az_list[_best_idx]
            _draw_rose_background(rose_pw)
            _plot_rose_data(rose_pw, _az_d, _az_p)
            _baz_r = np.radians(_pbaz)
            rose_pw.plot([0, 1.1 * np.sin(_baz_r)],
                         [0, 1.1 * np.cos(_baz_r)],
                         pen=pg.mkPen(theme.get('BAZ_MARKER'), width=2.5))

        # Advance frame
        samples_per_frame = max(1, int(speed * sr / 20.0))
        _data['frame'] = frame + samples_per_frame

    _anim_timer.timeout.connect(_animate)

    def _play():
        if _data.get('t_arr') is None:
            return
        if _data['playing']:
            _anim_timer.stop()
            _data['playing'] = False
            play_btn.setText("Play")
        else:
            _data['playing'] = True
            play_btn.setText("Pause")
            _anim_timer.start()

    def _stop():
        _anim_timer.stop()
        _data['playing'] = False
        _data['frame'] = 0
        play_btn.setText("Play")
        for reg in _win_regions:
            reg.setVisible(False)
        for cl in _cursor_lines:
            cl.setVisible(False)
        # Restore full-window rose diagram
        fk_result = _data.get('fk_result')
        if fk_result is not None:
            az_deg, az_pow = _azimuthal_power(fk_result['power'],
                                               fk_result['s_vals'])
            _draw_rose_background(rose_pw)
            _plot_rose_data(rose_pw, az_deg, az_pow)
            baz_rad = np.radians(fk_result['baz_deg'])
            rose_pw.plot([0, 1.1 * np.sin(baz_rad)],
                         [0, 1.1 * np.cos(baz_rad)],
                         pen=pg.mkPen(theme.get('BAZ_MARKER'), width=2.5))

    play_btn.clicked.connect(_play)
    stop_btn.clicked.connect(_stop)

    # ── Accept BAZ ───────────────────────────────────────────────────────────
    def _accept_baz():
        baz = _data.get('baz_deg')
        slow = _data.get('slow')
        fk_result = _data.get('fk_result')
        if baz is None or fk_result is None:
            res_lbl.setText("Run Compute first.")
            return
        db = _st._db[0]
        if db is None:
            res_lbl.setText("No project open -- open a project to save.")
            return

        arr = array_combo.currentData()
        if arr is None:
            return
        refsta = arr['refsta']
        chan = arr['traces'][0].stats.channel
        t_mid = (t0_spin.value() + t1_spin.value()) / 2.0

        try:
            arid = db.accept_fk_result(
                refsta=refsta,
                chan=chan,
                time_epoch=t_mid,
                azimuth=round(baz, 1),
                delaz=-1.0,
                slow=round(slow, 4),
                delslo=-1.0,
                snr=round(fk_result.get('snr', -1.0), 1),
            )
            # Override auth to GWV_ARRAY
            try:
                db.update_arrival(arid, {'auth': 'GWV_ARRAY'})
            except Exception:
                pass

            from ..plot.canvas import set_status
            set_status(f"Array BAZ stored: arid={arid} BAZ={baz:.1f}° "
                       f"Vel={fk_result['speed']:.0f} m/s")
            res_lbl.setText(f"Saved: arid={arid}  BAZ={baz:.1f}°  "
                            f"Vel={fk_result['speed']:.0f} m/s  "
                            f"Slow={slow:.4f} s/km")
        except Exception as e:
            res_lbl.setText(f"DB write failed: {e}")

    accept_btn.clicked.connect(_accept_baz)

    # ── Show ─────────────────────────────────────────────────────────────────
    dlg.show()
