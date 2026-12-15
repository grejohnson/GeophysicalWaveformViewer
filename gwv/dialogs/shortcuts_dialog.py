# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/shortcuts_dialog.py — Keyboard and mouse shortcuts reference pop-up.
"""
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QLabel, QScrollArea, QWidget, QPushButton,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from .. import theme


_SECTIONS = [
    ("Mouse", [
        ("Scroll wheel",                  "Scroll traces up / down"),
        ("Ctrl/⌘ + scroll wheel",         "Adjust amplitude of the trace under the cursor"),
        ("Left-click + drag",             "Pan the time axis"),
        ("Box Zoom mode + left drag",     "Draw a box to zoom to that exact region"),
        ("Middle-click",                  "Undo last zoom (return to previous view extent)"),
        ("Middle-drag",                   "Box-zoom to the dragged region"),
        ("Right-click  (Box Zoom mode)",  "Undo last zoom"),
        ("Left-click on trace",           "Select that station for the spectrogram (when spectrogram is open)"),
        ("Left-click on trace lane",      "Select that trace (highlighted with a thicker line)"),
        ("Ctrl/⌘ + left-click",           "Add / remove a trace from the selection"),
        ("Ctrl/⌘ + left-drag",            "Rubber-band select multiple trace lanes"),
        ("Pick mode [p] + left-click",    "Place a phase pick on a trace"),
    ]),
    ("Keyboard", [
        ("L",       "Toggle movable reference cursor (yellow dashed line)"),
        ("D",       "Toggle dual time-window cursor (green region — sets FK / PSD time range)"),
        ("C",       "Toggle crosshair with live amplitude readout (in the map window: toggle map crosshair)"),
        ("+  /  =", "Increase waveform amplitude (global)"),
        ("-",       "Decrease waveform amplitude (global)"),
        ("F",       "Cycle through the filter preset list"),
        ("K",       "Open the predicted-arrival phase selector"),
        ("P",       "Toggle pick mode"),
        ("A",       "Toggle auto-associate (new picks link to active origin)"),
        ("W",       "Show / hide pick uncertainty (deltim) bands"),
        ("Ctrl+Z",  "Undo last pick"),
        ("X",       "Hide selected trace(s) — project open: kept in project, Data ▸ Show Hidden Traces"),
        ("Shift+C", "Copy the selected trace into a new lane"),
        ("T",       "Zoom the time axis to the selected trace(s)' full extent"),
        ("Shift+Up / Shift+Down", "Extend trace selection one lane at a time"),
        ("Esc",     "Clear trace selection"),
        ("Ctrl+Shift+S", "Hi-res PNG capture of the active window (see File → Settings → Screen Capture)"),
    ]),
    ("Toolbar Controls", [
        ("Load Files",      "Open SAC, MiniSEED, or wfdisc files"),
        ("Load Project",    "Open a saved project (restores session state)"),
        ("Set/Load Origin(s)", "Set event origin (lat / lon / time) or import a text event list"),
        ("Filter preset",   "Named bandpass presets — cycle with the F key"),
        ("Low / High Hz",   "Bandpass filter corner frequencies"),
        ("Poles / Causal",  "Butterworth filter order and causal / zero-phase toggle"),
        ("Apply (filter)",  "Apply the current bandpass filter and redraw"),
        ("Trace Extent",    "Zoom the time axis to the selected trace(s)' full extent — shortcut T"),
        ("Box Zoom",        "Toggle rubber-band box zoom mode"),
        ("Relative Amp",    "Common scale within each phenomenological group (seismic / infrasound) — preserves relative amplitudes"),
        ("Normalize Amp",   "Scale each trace independently to fill its lane"),
        ("Visible lanes",   "Number of traces shown at once (auto-limited to number of loaded traces)"),
        ("Amp +  /  Amp −", "Step waveform amplitude up / down (global)"),
        ("Horiz 🔍 +  /  Horiz 🔍 −", "Zoom the time axis in (halve the span) / out (double it)"),
        ("⌂ Full Extent",   "Reset zoom to full time extent and default amplitude"),
    ]),
    ("Menus", [
        ("File → Settings → Screen Capture", "Scale and Line Weight for hi-res PNG capture (Ctrl+Shift+S)"),
        ("View → Predicted Arrivals",     "Choose phases for predicted-arrival overlays"),
        ("View → Relative Amplitude",     "Common scale within seismic / infrasound groups"),
        ("View → Normalize Amp",          "Scale each trace independently to fill its lane"),
        ("View → Sort by Station",        "Sort traces alphabetically by station code"),
        ("View → Sort by Channel",        "Sort traces alphabetically by channel, then distance, then station"),
        ("View → Sort by Data Type",      "Seismic, then infrasound, hydroacoustic, weather — each by distance"),
        ("View → Sort by Locid",          "Sort traces by location code, then distance, then station"),
        ("View → Sort by Distance",       "Sort traces by distance from event origin"),
        ("View → Sort by Magnitude",      "Sort traces by matched event magnitude, largest first"),
        ("View → Sort by Time",           "Sort traces by start time"),
        ("View → Align Absolute / Relative", "Time axis in UTC or relative to trace start (t=0)"),
        ("View → Align on Pick",          "Align traces on a chosen phase pick — picks form a vertical line"),
        ("Analyze → Correlate",           "Cross-correlate traces in the dual-cursor window: CC, lags, Align by Lag"),
        ("View → Box Zoom",               "Toggle rubber-band box zoom mode"),
        ("View → Zoom Out",               "Double the visible time span from center"),
        ("View → Color",                  "Switch waveform color palette"),
        ("View → Light Mode",             "Toggle light / dark theme"),
        ("Analyze → Instrument Response", "View response curve; remove instrument response"),
        ("Analyze → Toggle Spectrogram",  "Show / hide spectrogram panel"),
        ("Analyze → Map",                 "Station map with FK beam direction overlay"),
        ("Analyze → FK",                  "Frequency–wavenumber beamforming"),
        ("Analyze → FK Trend",            "Sliding-window FK back-azimuth / slowness vs time"),
        ("Analyze → PSD",                 "Power spectral density with noise-model overlays"),
        ("Analyze → Polarization (3C Seismic)", "Three-component particle-motion back-azimuth and incidence"),
        ("Analyze → Array Analysis (Infrasound)", "Coherence, trace velocity, semblance, and azimuthal power"),
        ("Analyze → Magnitude (mb)",      "Station and network magnitude from measured amplitudes"),
        ("Analyze → Picks → Pick table",  "View and export all picks"),
        ("Analyze → Location → Locate Event", "Geiger least-squares event location from associated picks"),
        ("Analyze → Location → Fetch More Data for Event", "Download waveforms for bulletin stations not yet loaded"),
        ("Data → Import Metadata",        "Load site / sitechan / CSS metadata"),
        ("Data → Import Bulletin (ISC/IDC)", "Search a bulletin server; import events, optionally with waveforms"),
        ("Data → Save SAC / wfdisc / ASDF", "Export processed waveforms"),
        ("Data → Download from FDSN",     "Stream data from IRIS or other FDSN servers"),
        ("Project → Save Project",        "Save current session (opens New Project dialog if unsaved)"),
    ]),
]


def shortcuts_dialog():
    from .. import state as _st
    parent = _st.main_window[0]

    dlg = QDialog(parent)
    dlg.setWindowTitle("Keyboard & Mouse Shortcuts")
    dlg.resize(640, 580)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_CANVAS')}; color:{theme.get('FG_TEXT')};")

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    # Scrollable content area
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setStyleSheet(
        f"QScrollArea {{ border: none; background: {theme.get('BG_CANVAS')}; }}"
        f"QScrollBar:vertical {{ background:{theme.get('BG_PANEL')}; width:12px; border:none; }}"
        f"QScrollBar::handle:vertical {{ background:{theme.get('BORDER')}; border-radius:6px; margin:2px; }}"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }"
    )

    content = QWidget()
    content.setStyleSheet(f"background:{theme.get('BG_CANVAS')};")
    cl = QVBoxLayout(content)
    cl.setContentsMargins(18, 14, 18, 14)
    cl.setSpacing(4)

    mono  = QFont("Courier New", 11)
    plain = QFont("Arial", 11)

    for section_title, rows in _SECTIONS:
        # Section header
        hdr = QLabel(section_title)
        hdr.setFont(QFont("Arial", 13, QFont.Weight.Bold))
        hdr.setStyleSheet(
            f"color:{theme.get('ACCENT_LIGHT')}; padding:8px 0px 4px 0px; "
            f"background:{theme.get('BG_CANVAS')};")
        cl.addWidget(hdr)

        # Separator line
        sep = QWidget()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{theme.get('BORDER')};")
        cl.addWidget(sep)

        for key, desc in rows:
            row_w = QWidget()
            row_w.setStyleSheet(f"background:{theme.get('BG_CANVAS')};")
            row_l = QVBoxLayout(row_w)
            row_l.setContentsMargins(0, 2, 0, 2)
            row_l.setSpacing(0)

            # Key / action label
            key_lbl = QLabel(key)
            key_lbl.setFont(mono)
            # Audit: SHORTCUT_KEY is an alias of WARNING (theme_audit.md L31/82)
            key_lbl.setStyleSheet(
                f"color:{theme.get('WARNING')}; background:{theme.get('BG_PANEL')}; "
                f"padding:2px 6px; border-radius:3px;")
            key_lbl.setFixedWidth(240)

            # Description
            desc_lbl = QLabel(desc)
            desc_lbl.setFont(plain)
            desc_lbl.setStyleSheet(
                f"color:{theme.get('FG_TEXT')}; padding:2px 8px; "
                f"background:{theme.get('BG_CANVAS')};")
            desc_lbl.setWordWrap(True)

            pair = QWidget()
            pair.setStyleSheet(f"background:{theme.get('BG_CANVAS')};")
            pair_l = __import__("PySide6.QtWidgets", fromlist=["QHBoxLayout"]).QHBoxLayout(pair)
            pair_l.setContentsMargins(4, 1, 4, 1)
            pair_l.setSpacing(0)
            pair_l.addWidget(key_lbl)
            pair_l.addWidget(desc_lbl, stretch=1)
            cl.addWidget(pair)

        cl.addSpacing(6)

    cl.addStretch()
    scroll.setWidget(content)
    outer.addWidget(scroll, stretch=1)

    # Close button
    close_btn = QPushButton("Close")
    close_btn.setFont(QFont("Arial", 11))
    _in_bg = theme.get('BG_INPUT')
    close_btn.setStyleSheet(
        f"background:{_in_bg}; color:{theme.fg_for(_in_bg)}; "
        f"border:none; padding:6px 20px; margin:8px;")
    close_btn.clicked.connect(dlg.accept)
    outer.addWidget(close_btn, alignment=Qt.AlignmentFlag.AlignRight)

    dlg.show()
