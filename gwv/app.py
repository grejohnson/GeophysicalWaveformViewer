# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
app.py — Qt application wiring: window creation, widget layout, signal
connections, keyboard shortcuts, and event-loop startup.

Call main() to launch the application.
"""
from gwv.constants import dbg as _dbg
import os
import sys

os.environ["PYQTGRAPH_QT_LIB"] = "PySide6"
import pyqtgraph as pg
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QLineEdit, QPushButton, QFrame, QScrollBar, QSpinBox,
    QDoubleSpinBox,
    QToolButton, QComboBox, QGraphicsDropShadowEffect,
    QStylePainter, QStyleOptionButton, QStyleOptionToolButton, QStyle,
)
from PySide6.QtGui import (
    QFont, QKeySequence, QColor,
    QActionGroup,
)
from PySide6.QtCore import Qt

from . import state as _st
from . import theme
from .constants import MAX_VISIBLE_LANES
from .signals import init_signals
from .presets import init_presets, _presets, _manage_presets
from .widgets.axis import _MultiLineLeftAxis, _WheelViewBox
from .widgets.detachable import _DetachablePanel
from .plot.info_ruler import _InfoRuler
from .plot import canvas as _canvas
from .plot import cursors as _cursors
from .plot import spectrogram as _sgram_mod
from .trace_io import (load_files, save_sac_files, save_wfdisc_files,
                       save_asdf_file, import_metadata_file, clear_data,
                       cut_to_dual_cursor, _check_metadata_on_load)


# ── Widget factory helpers ────────────────────────────────────────────────────

def _themed(widget, ss_fn):
    """Apply ss_fn() as *widget*'s stylesheet now and on every theme toggle."""
    widget.setStyleSheet(ss_fn())
    theme.bus.changed.connect(lambda _n, w=widget, f=ss_fn: w.setStyleSheet(f()))
    return widget


def _float_shadow(w):
    """Bottom-biased drop shadow (bleeding to the sides) so main-window
    buttons read as floating above the toolbar."""
    sh = QGraphicsDropShadowEffect(w)
    sh.setBlurRadius(9)
    sh.setOffset(0, 2)
    sh.setColor(QColor(0, 0, 0, 130))
    w.setGraphicsEffect(sh)
    return w


class _ShadowTextButton(QPushButton):
    """QPushButton that paints its label twice — a dark offset copy under
    the real text — so the alphanumerics float like the button itself.
    Background/border still come from the stylesheet; the foreground
    color is stashed on ._fg by the style closure (QSS 'color' is not
    recoverable at paint time)."""

    def paintEvent(self, ev):
        p = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        txt, opt.text = opt.text, ""
        p.drawControl(QStyle.ControlElement.CE_PushButton, opt)
        r = opt.rect
        if opt.state & QStyle.StateFlag.State_Sunken:
            r = r.translated(1, 1)      # text depresses with the button
        p.setFont(self.font())
        # 1 px drop at low alpha: reads as relief, not blur, at 10-11 pt
        p.setPen(QColor(0, 0, 0, 70))
        p.drawText(r.translated(0, 1), Qt.AlignmentFlag.AlignCenter, txt)
        p.setPen(QColor(getattr(self, "_fg", None)
                        or self.palette().buttonText().color()))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, txt)


class _ShadowTextToolButton(QToolButton):
    """QToolButton twin of _ShadowTextButton (menu-bar buttons)."""

    def paintEvent(self, ev):
        p = QStylePainter(self)
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        txt, opt.text = opt.text, ""
        p.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        r = opt.rect
        p.setFont(self.font())
        p.setPen(QColor(0, 0, 0, 70))
        p.drawText(r.translated(0, 1), Qt.AlignmentFlag.AlignCenter, txt)
        p.setPen(QColor(theme.fg_for('BG_INPUT')))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, txt)


def _btn(text, color, fn, bold=True, size=10, tip=None, narrow=False,
         fix_w=None):
    """*color* is a theme token name (e.g. "SUCCESS") or a literal "#rrggbb".
    *narrow* halves the horizontal footprint (compact +/- style buttons).
    *fix_w* pins the CONTENT width (px) via the stylesheet — QSS min-width
    overrides setFixedWidth() after polish, so widths MUST be set here."""
    b = _ShadowTextButton(text)
    if tip:
        b.setToolTip(tip)

    def _ss():
        c = theme.get(color) if color in theme.DARK else color
        b._fg = theme.fg_for(c)     # read back by _ShadowTextButton.paintEvent

        # Vertical bevel gradient (light top → dark bottom) makes the button
        # read as raised; pressed inverts it so the button visually depresses.
        def _grad(base, invert=False):
            top = theme.mix(base, "#ffffff", 0.16)
            bot = theme.mix(base, "#000000", 0.12)
            if invert:
                top, bot = bot, top
            return (f"qlineargradient(x1:0, y1:0, x2:0, y2:1,"
                    f" stop:0 {top}, stop:1 {bot})")

        return f"""
        QPushButton {{
            background: {_grad(c)};
            color: {theme.fg_for(c)};
            border: 0.5px solid {theme.get('OUTLINE')};
            padding: 6px {4 if narrow else 14}px;
            border-radius: 4px;
            min-width: {fix_w or (22 if narrow else 60)}px;
            {f'max-width: {fix_w}px;' if fix_w else ''}
        }}
        QPushButton:hover {{
            background: {_grad(theme.hover(c))};
        }}
        QPushButton:pressed {{
            background: {_grad(theme.pressed(c), invert=True)};
        }}
    """
    _themed(b, _ss)
    b.setFont(QFont("Arial", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
    b.clicked.connect(fn)
    return _float_shadow(b)


def _sep():
    f = QFrame()
    f.setFrameShape(QFrame.Shape.VLine)
    f.setFixedWidth(1)
    f.setFixedHeight(28)
    _themed(f, lambda: f"background:{theme.get('OUTLINE')};")
    return f


def _lbl(text, size=10):
    l = QLabel(text)
    _themed(l, lambda: (
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};"
        " padding: 0px 2px;"))
    l.setFont(QFont("Arial", size))
    return l


def _entry(default, char_width=6):
    e = QLineEdit(default)
    _themed(e, lambda: f"""
        QLineEdit {{
            background: {theme.get('BG_INPUT')};
            color: {theme.fg_for('BG_INPUT')};
            border: 0.5px solid {theme.get('OUTLINE')};
            border-radius: 3px;
            padding: 4px 6px;
        }}
        QLineEdit:focus {{
            border: 1px solid {theme.get('ACCENT')};
        }}
    """)
    e.setFont(QFont("Arial", 12))
    e.setFixedWidth(char_width * 13)
    return _float_shadow(e)


def _menu_ss():
    return f"""
    QMenu           {{ background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};
                      border:1px solid {theme.get('BORDER')}; padding:2px; }}
    QMenu::item     {{ padding:3px 18px 3px 24px; }}
    QMenu::item:selected {{ background:{theme.get('ACCENT')}; }}
    QMenu::item:disabled {{ color:{theme.get('FG_DISABLED')}; }}
    QMenu::separator{{ height:1px; background:{theme.get('BORDER')}; margin:3px 4px; }}
    QMenu::indicator:checked {{ width:8px; height:8px; left:6px; }}
"""


def _tb_ss():
    return f"""
    QToolButton            {{ background:{theme.get('BG_INPUT')};
                             color:{theme.fg_for('BG_INPUT')};
                             border:0.5px solid {theme.get('OUTLINE')};
                             border-radius:4px;
                             padding:4px 10px; }}
    QToolButton:hover      {{ background:{theme.get('BORDER')}; }}
    QToolButton:pressed    {{ background:{theme.get('ACCENT')}; }}
    QToolButton::menu-indicator {{ image:none; }}
"""


def _section(menu, title):
    a = menu.addAction(f"  {title}")
    a.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    a.setEnabled(False)


def _tb(text, menu):
    w = _ShadowTextToolButton()
    w.setText(text)
    w.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    _themed(w, _tb_ss)
    w.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    w.setMenu(menu)
    return _float_shadow(w)


# ── Filter callbacks (need widget refs — defined after layout) ────────────────

def _apply_filter(*_):
    from .plot.canvas import set_status
    from .actions import set_filter
    fmin_e = _st.state.get("_fmin_entry")
    fmax_e = _st.state.get("_fmax_entry")
    if fmin_e is None or fmax_e is None:
        return
    try:
        # Blank (or 0) box disables that corner: low only → highpass,
        # high only → lowpass, both → bandpass.
        _lo_txt = fmin_e.text().strip()
        _hi_txt = fmax_e.text().strip()
        fmin = float(_lo_txt) if _lo_txt else 0.0
        fmax = float(_hi_txt) if _hi_txt else 0.0
        if fmin <= 0 and fmax <= 0:
            set_status("Invalid filter: set low (HP), high (LP), or both (BP)")
            return
        if fmin > 0 and fmax > 0 and fmax <= fmin:
            set_status("Invalid filter: need 0 < low < high")
            return
        # Per-trace Nyquist: a trace whose sample rate can't support the
        # corners is drawn unfiltered (process_trace skips it) — one slow
        # channel must NOT veto the filter for everyone (a 20 Hz
        # infrasound lane used to block 5-10 Hz on 40 Hz seismic lanes).
        # Refuse only when NO loaded trace supports the corners.
        _nyq_note = ""
        traces = _st.state.get("unique_traces", [])
        if traces:
            def _unsupported(tr):
                nyq = tr.stats.sampling_rate / 2.0
                return (fmax if fmax > 0 else fmin) >= nyq
            n_bad = sum(1 for tr in traces if _unsupported(tr))
            if n_bad == len(traces):
                _c = fmax if fmax > 0 else fmin
                max_nyq = max(tr.stats.sampling_rate / 2.0 for tr in traces)
                set_status(f"Filter ignored: {_c:g} Hz ≥ Nyquist of every "
                           f"loaded trace (max {max_nyq:.1f} Hz)")
                return
            if n_bad:
                _nyq_note = (f"  ·  {n_bad} trace(s) left unfiltered "
                             f"(corner ≥ Nyquist)")
        combo = _st._preset_combo[0]
        if combo is not None:
            try:
                combo.blockSignals(True)
                combo.setCurrentIndex(
                    next((i for i, (n, lo, hi) in enumerate(_presets)
                          if lo == fmin and hi == fmax), len(_presets) - 1))
                combo.blockSignals(False)
            except Exception as e:
                _dbg(1, f"app._apply_filter swallowed: {e}")

        # Store poles and causal settings
        poles_w = _st.state.get("_filter_poles")
        causal_w = _st.state.get("_filter_causal")
        if poles_w is not None:
            _st.state["filter_poles"] = poles_w.value()
        if causal_w is not None:
            _st.state["filter_causal"] = causal_w.isChecked()

        sel = _st.state.get("selected_traces", set())
        if sel:
            # Per-slot filter: apply only to selected traces
            for sid in sel:
                _st._slot_filter[sid] = (fmin, fmax)
            # Invalidate cache for selected slots only
            _st.state["cache"] = {k: v for k, v in _st.state["cache"].items()
                                  if k[0] not in sel}
            n_sel = len(sel)
            from .dsp import filter_label
            set_status(f"{filter_label(fmin, fmax)} applied to {n_sel} "
                       f"selected trace(s){_nyq_note}")
            # Re-apply the last scale mode — filtered data changes amplitude,
            # so drawing at the stale scale forces a manual renormalize.
            if _st.state.get("_last_scale_mode") == "equalize":
                _st.state["_pending_equalize_waveforms"] = True
            else:
                _st.state["_pending_scale_waveforms"] = True
            from .plot.canvas import redraw
            redraw()
        else:
            # Global filter: apply to all traces (clears per-slot overrides)
            _st._slot_filter.clear()
            set_filter(fmin, fmax)
            if _nyq_note:
                from .dsp import filter_label
                set_status(f"{filter_label(fmin, fmax)}{_nyq_note}")

        if combo is not None:
            combo.setFocus()
    except ValueError:
        set_status("Invalid filter values")


# Lanes dropdown values: by ones up to 20, then 30/40/50, then 70
_LANE_STEPS = list(range(1, 21)) + [30, 40, 50, 70]


def _lane_options(n_max):
    """Dropdown values capped at n_max; n_max itself is always offered so
    every loaded trace can be shown (e.g. 25 traces → 1..20, 25)."""
    opts = [v for v in _LANE_STEPS if v <= n_max]
    if not opts or opts[-1] != n_max:
        opts.append(n_max)
    return opts


def _sync_lanes_combo(v):
    """Point the lanes combo at value *v* (nearest listed option ≤ v)
    without re-triggering _on_lanes_changed."""
    combo = _st._lanes_combo[0]
    if combo is None or combo.count() == 0:
        return
    idx = combo.findText(str(int(v)))
    if idx < 0:
        vals = [int(combo.itemText(i)) for i in range(combo.count())]
        idx = max((i for i, x in enumerate(vals) if x <= v), default=0)
    combo.blockSignals(True)
    combo.setCurrentIndex(idx)
    combo.blockSignals(False)


def _on_lanes_changed(idx):
    from .plot.canvas import redraw, _refresh_picks
    combo = _st._lanes_combo[0]
    try:
        _st.VISIBLE_LANES = int(combo.currentText())
    except (AttributeError, ValueError):
        _st.VISIBLE_LANES = idx + 1
    redraw()
    # Picks culled outside the previous lane window (item=None) are only
    # re-rendered by refresh_picks — redraw()/refresh_traces never touches
    # them, so growing the window (20→46) left higher-lane picks invisible
    # until the next scroll.  Mirror the box-zoom path (canvas.py lane snap).
    _refresh_picks()


def _update_lanes_combo():
    """Rebuild the visible-lanes dropdown, capped at
    min(MAX_VISIBLE_LANES, n_traces)."""
    combo = _st._lanes_combo[0]
    if combo is None:
        return
    n = len(_st.state.get("unique_traces", []))
    new_max = max(1, min(MAX_VISIBLE_LANES, n))
    combo.blockSignals(True)
    combo.clear()
    for v in _lane_options(new_max):
        combo.addItem(str(v))
    combo.blockSignals(False)
    # Clamp VISIBLE_LANES to the new max and restore selection
    _st.VISIBLE_LANES = min(_st.VISIBLE_LANES, new_max)
    _sync_lanes_combo(_st.VISIBLE_LANES)


# ── Main builder ──────────────────────────────────────────────────────────────

def main():
    import argparse
    from . import constants as _const
    _parser = argparse.ArgumentParser(prog="gwv", add_help=False)
    _parser.add_argument("--debug", nargs="?", const=5, default=None,
                         type=int, metavar="LEVEL",
                         help="Debug verbosity 1-10 (bare --debug = 5)")
    _args, _remaining = _parser.parse_known_args()
    if _args.debug is not None:
        _const.DEBUG_LEVEL = max(0, min(10, _args.debug))
        _const.DEBUG = _const.DEBUG_LEVEL >= 5
    sys.argv = [sys.argv[0]] + _remaining   # strip --debug before Qt sees argv

    from .analysis.project import _clear_fdsn_cache
    _clear_fdsn_cache()  # clear any leftover scratch files from the previous session

    # Always-present DB: sessionless operation uses an in-memory SQLite DB
    # so all code paths (picks, metadata, event bar) work without a project.
    from .analysis.db import create_temp_db
    _st._db[0] = create_temp_db()
    # Must be set before QApplication
    pg.setConfigOptions(antialias=True, useOpenGL=True)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    # Theme (dark/light) — restore saved choice before the first paint
    theme.load_saved_theme()
    app.setPalette(theme.qpalette())
    # App-level tooltip rule: widgets styled with class selectors (QPushButton
    # {...}) don't cascade colors into their tooltips, so without this the
    # main-window/spectrogram tooltips render black-on-dark in dark mode.
    def _app_ss():
        return (f"QToolTip {{ background-color:{theme.get('BG_INPUT')};"
                f" color:{theme.fg_for('BG_INPUT')};"
                f" border:1px solid {theme.get('OUTLINE')};"
                f" padding:2px 4px; }}")
    app.setStyleSheet(_app_ss())
    theme.bus.changed.connect(lambda _n: (app.setPalette(theme.qpalette()),
                                          app.setStyleSheet(_app_ss())))

    # Suppress cosmetic Qt painter warning from large coastline paths
    from PySide6.QtCore import qInstallMessageHandler
    def _qt_msg_filter(msg_type, context, message):
        if "Painter path exceeds" in message:
            return
        import sys
        print(message, file=sys.stderr)
    qInstallMessageHandler(_qt_msg_filter)

    # Signals bus (requires QApplication to exist)
    sigs = init_signals()

    # Load filter presets from disk
    init_presets()

    # Load screen-capture scale from disk
    from .plot import export as _export
    _export.init_capture_scale()

    # Pre-build QPens for trace rendering
    _canvas._PENS = [pg.mkPen(c, width=0.7) for c in theme.colors()]

    # Wire canvas timers (xrange debounce, yrange lane snap)
    _canvas._xrange_timer.timeout.connect(_canvas._apply_xrange)
    _canvas._yrange_timer.timeout.connect(_canvas._apply_ysnap)

    # Wire spectrogram debounce timer
    _sgram_mod._get_sgram_timer()  # creates timer and connects timeout

    # ── Main window ───────────────────────────────────────────────────────────
    class _MainWindow(QMainWindow):
        def closeEvent(self, ev):
            from .dialogs.project_dialog import confirm_unsaved
            if confirm_unsaved("quitting"):
                _p = _st._project[0]
                if _p is not None:
                    from .analysis.project import close_project
                    try:
                        close_project(_p)
                    except Exception as e:
                        print(f"  close_project on quit: {e}")
                ev.accept()
            else:
                ev.ignore()

    win = _MainWindow()
    win.setWindowTitle("Geophysical Waveform Viewer")

    # Refresh the "• " unsaved marker when the dirty flag flips
    from PySide6.QtCore import QTimer as _QT
    _dirty_seen = [None]
    def _poll_dirty():
        _p = _st._project[0]
        _d = bool(_p is not None and _p.dirty)
        if _d != _dirty_seen[0]:
            _dirty_seen[0] = _d
            from .plot.canvas import _update_title
            _update_title()
    _dirty_timer = _QT(win)
    _dirty_timer.timeout.connect(_poll_dirty)
    _dirty_timer.start(1000)
    win.resize(1300, 820)
    _st.main_window[0] = win

    central = QWidget()
    _themed(central, lambda: f"background:{theme.get('BG_CANVAS')};")
    win.setCentralWidget(central)
    main_layout = QVBoxLayout(central)
    main_layout.setContentsMargins(0, 0, 0, 0)
    main_layout.setSpacing(0)

    # ── Toolbar row 1 ─────────────────────────────────────────────────────────
    ctrl_widget = QWidget()
    _themed(ctrl_widget, lambda: f"background:{theme.get('BG_PANEL')};")
    ctrl_layout = QHBoxLayout(ctrl_widget)
    ctrl_layout.setContentsMargins(8, 4, 8, 4)
    ctrl_layout.setSpacing(6)
    main_layout.addWidget(ctrl_widget)

    ctrl_layout.addWidget(_btn("📁  Load Project", "SUCCESS",
                               lambda: _lazy("project_dialog", "open_project_dialog")(), size=12,
                               tip="Save/load a GWV project — waveforms, origins,\n"
                                   "picks, filters and view state."))
    ctrl_layout.addWidget(_btn("📂  Load Files", "SUCCESS", load_files, size=12,
                               tip="Load waveform files (SAC, MiniSEED, CSS wfdisc, ...)."))
    ctrl_layout.addWidget(_btn("📍 Set/Load Origin(s)", "SUCCESS",
                               lambda: _lazy("event_dialog", "set_event_dialog")(), size=12,
                               tip="Set an event origin manually or import origins\n"
                                   "from an event-list file."))
    ctrl_layout.addWidget(_btn("?  Help", "BORDER",
                               lambda: _lazy("shortcuts_dialog", "shortcuts_dialog")(), size=12,
                               tip="Keyboard shortcuts and mouse controls."))

    # ── Menu bar ──────────────────────────────────────────────────────────────
    def _menubar_ss():
        return f"""
        QMenuBar {{
            background: {theme.get('BG_PANEL')}; color: {theme.get('FG_TEXT')};
            font-family: Arial; font-size: 13pt;
            spacing: 0px; padding: 2px 4px;
        }}
        QMenuBar::item {{ background: transparent; padding: 4px 12px; border-radius: 4px; }}
        QMenuBar::item:selected {{ background: {theme.get('BG_INPUT')}; }}
        QMenuBar::item:pressed  {{ background: {theme.get('ACCENT')}; }}
        QMenu {{
            background: {theme.get('BG_PANEL')}; color: {theme.get('FG_TEXT')};
            border: 1px solid {theme.get('BORDER')};
            font-family: Arial; font-size: 12pt; padding: 4px 0px;
        }}
        QMenu::item {{ padding: 5px 28px 5px 20px; }}
        QMenu::item:selected {{ background: {theme.get('ACCENT')}; color: white; }}
        QMenu::item:disabled {{ color: {theme.get('FG_DISABLED')}; }}
        QMenu::separator {{ height: 1px; background: {theme.get('BORDER')}; margin: 3px 8px; }}
    """
    menubar = win.menuBar()
    menubar.setNativeMenuBar(False)
    _themed(menubar, _menubar_ss)

    # File menu
    file_menu = menubar.addMenu("File")
    settings_menu = file_menu.addMenu("Settings")
    capture_menu = settings_menu.addMenu("Screen Capture")
    scale_menu = capture_menu.addMenu("Scale")
    _scale_grp = QActionGroup(scale_menu)
    _scale_grp.setExclusive(True)
    for _s in _export.SCALES:
        _a = scale_menu.addAction(f"{_s}x")
        _a.setCheckable(True)
        _a.setChecked(_s == _export.get_scale())
        _a.triggered.connect(lambda checked, s=_s: _export.set_scale(s))
        _scale_grp.addAction(_a)
    lw_menu = capture_menu.addMenu("Line Weight")
    _lw_grp = QActionGroup(lw_menu)
    _lw_grp.setExclusive(True)
    for _w in _export.LINE_WEIGHTS:
        _a = lw_menu.addAction(f"{_w:g} px")
        _a.setCheckable(True)
        _a.setChecked(_w == _export.get_line_weight())
        _a.triggered.connect(lambda checked, w=_w: _export.set_line_weight(w))
        _lw_grp.addAction(_a)
    file_menu.addSeparator()
    file_menu.addAction("Quit").triggered.connect(win.close)

    # Help menu
    help_menu = menubar.addMenu("Help")
    help_menu.addAction("Keyboard & Mouse Shortcuts").triggered.connect(
        lambda: _lazy("shortcuts_dialog", "shortcuts_dialog")())

    # Project menu
    project_menu = menubar.addMenu("Project")
    project_menu.addAction("New Project…").triggered.connect(
        lambda: _lazy("project_dialog", "new_project_dialog")())
    project_menu.addAction("Open Project…").triggered.connect(
        lambda: _lazy("project_dialog", "open_project_dialog")())
    project_menu.addSeparator()
    project_menu.addAction("Save Project").triggered.connect(
        lambda: _lazy("project_dialog", "save_project_action")())

    # Data menu
    data_menu = menubar.addMenu("Data")
    data_menu.addAction("📂  Load Files…").triggered.connect(load_files)
    data_menu.addSeparator()
    data_menu.addAction("💾  Save SAC Files…").triggered.connect(save_sac_files)
    data_menu.addAction("💾  Save wfdisc + SAC…").triggered.connect(save_wfdisc_files)
    data_menu.addAction("💾  Export ASDF…").triggered.connect(save_asdf_file)
    data_menu.addSeparator()
    data_menu.addAction("📋  Import Metadata…").triggered.connect(import_metadata_file)
    data_menu.addAction("📤  Export CSS Tables…").triggered.connect(
        lambda: _lazy("export_dialog", "export_css_dialog")())
    data_menu.addAction("📍  Fetch Missing Coordinates…").triggered.connect(
        lambda: _lazy("fetch_coords_dialog", "fetch_missing_coords_dialog")())
    data_menu.addAction("🌐  Import Bulletin (ISC/IDC)…").triggered.connect(
        lambda: _lazy("bulletin_dialog", "bulletin_dialog")())
    data_menu.addAction("⚖  Compare Bulletins…").triggered.connect(
        lambda: _lazy("bulletin_compare", "bulletin_compare_dialog")())
    data_menu.addAction("🗂  Edit Metadata…").triggered.connect(
        lambda: _lazy("metadata_dialog", "metadata_dialog")())
    data_menu.addSeparator()
    def _clear_all_guarded():
        from .dialogs.project_dialog import confirm_unsaved
        if confirm_unsaved("clearing all data"):
            clear_data()
    data_menu.addAction("🗑  Clear All Data").triggered.connect(_clear_all_guarded)
    data_menu.addSeparator()
    _cut_action = data_menu.addAction("✂️  Cut Data (double-line cursor)")
    _cut_action.triggered.connect(cut_to_dual_cursor)
    _cut_action.setEnabled(False)
    # Shortcut registered with the other QShortcuts (Shift+C) — a shortcut
    # on the QAction itself would be inactive while the action is disabled.
    _copy_action = data_menu.addAction("📄  Copy Trace to New Lane\tShift+C")
    _copy_action.triggered.connect(
        lambda: _lazy_top("plot.canvas", "copy_selected_trace")())
    _copy_action.setEnabled(False)
    _hidden_action = data_menu.addAction("👁  Show Hidden Traces…")
    _hidden_action.triggered.connect(
        lambda: _lazy("hidden_traces_dialog", "hidden_traces_dialog")())
    _hidden_action.setEnabled(False)

    def _on_data_menu_show():
        _cut_action.setEnabled(
            _st._dual_region[0] is not None
            and len(_st.state.get("selected_traces", ())) > 0)
        _copy_action.setEnabled(
            len(_st.state.get("selected_traces", ())) == 1)
        _n_hid = len(_st.state.get("hidden_traces") or ())
        _hidden_action.setText(f"👁  Show Hidden Traces ({_n_hid})…" if _n_hid
                               else "👁  Show Hidden Traces…")
        _hidden_action.setEnabled(_n_hid > 0)
    data_menu.aboutToShow.connect(_on_data_menu_show)
    data_menu.addSeparator()
    data_menu.addAction("📡  Download from FDSN…").triggered.connect(
        lambda: _lazy("fdsn_dialog", "download_data_dialog")())

    # View menu

    # View menu
    view_menu = menubar.addMenu("View")
    _themed(view_menu, _menu_ss)
    # Predicted arrivals phase selector pop-up ('k' opens it too)
    from . import predictions as _pred
    view_menu.addAction("Predicted Arrivals…").triggered.connect(
        lambda: _lazy("predictions_dialog", "predictions_dialog")())
    view_menu.addSeparator()
    view_menu.addAction("Relative Amplitude").triggered.connect(
        lambda: _lazy_top("plot.cursors", "scale_waveforms")())
    view_menu.addAction("Normalize Amp").triggered.connect(
        lambda: _lazy_top("plot.cursors", "equalize_waveforms")())
    view_menu.addSeparator()
    view_menu.addAction("Sort by Station").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_station")())
    view_menu.addAction("Sort by Channel").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_channel")())
    view_menu.addAction("Sort by Data Type").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_data_type")())
    view_menu.addAction("Sort by Locid").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_locid")())
    view_menu.addAction("Sort by Distance").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_distance")())
    view_menu.addAction("Sort by Magnitude").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_magnitude")())
    view_menu.addAction("Sort by Time").triggered.connect(
        lambda: _lazy_top("plot.canvas", "sort_by_time")())
    view_menu.addSeparator()
    view_menu.addAction("Align Absolute (UTC)").triggered.connect(
        _lazy_top("plot.canvas", "align_absolute"))
    view_menu.addAction("Align Relative (t=0)").triggered.connect(
        _lazy_top("plot.canvas", "align_relative"))
    view_menu.addAction("Align on Pick…").triggered.connect(
        _lazy_top("plot.canvas", "align_on_pick"))
    view_menu.addSeparator()
    color_menu = view_menu.addMenu("Color")
    _themed(color_menu, _menu_ss)
    _cmap_group = QActionGroup(color_menu)
    _cmap_group.setExclusive(True)
    for _cmap_name in theme.colormaps():
        _act = color_menu.addAction(_cmap_name)
        _act.setCheckable(True)
        _act.setChecked(_cmap_name == "Default")
        _act.triggered.connect(
            lambda _checked, n=_cmap_name: __import__(
                "gwv.plot.canvas", fromlist=["set_colormap"]
            ).set_colormap(n)
        )
        _cmap_group.addAction(_act)
    view_menu.addSeparator()
    view_menu.addAction("Box Zoom").triggered.connect(
        lambda: _lazy_top("plot.cursors", "toggle_zoom_mode")())
    view_menu.addAction("Zoom Out").triggered.connect(
        lambda: _lazy_top("plot.cursors", "zoom_out")())
    _tooltip_action = view_menu.addAction("Trace Tooltips")
    _tooltip_action.setCheckable(True)
    _tooltip_action.setChecked(True)

    def _toggle_trace_tooltips(checked):
        # NOTE: not via _lazy_top — that returns a NO-ARG caller, so the
        # checked state can't be forwarded through it.
        from .plot.cursors import set_hover_info_enabled
        set_hover_info_enabled(checked)
    _tooltip_action.triggered.connect(_toggle_trace_tooltips)
    view_menu.addSeparator()
    _light_action = view_menu.addAction("☀  Light Mode")
    _light_action.setCheckable(True)
    _light_action.setChecked(not theme.is_dark())
    _light_action.triggered.connect(
        lambda checked: theme.set_theme("light" if checked else "dark"))
    # Keep the checkbox in sync if the theme is switched from elsewhere
    theme.bus.changed.connect(
        lambda n: _light_action.setChecked(n == "light"))

    # Analyze menu
    analyze_menu = menubar.addMenu("Analyze")
    analyze_menu.addAction("📈  Instrument Response…").triggered.connect(
        lambda: _lazy("response_dialog", "response_dialog")())
    analyze_menu.addAction("🧮  Check CSS Calibration…").triggered.connect(
        lambda: _lazy("calib_check_dialog", "calib_check_dialog")())
    analyze_menu.addSeparator()
    analyze_menu.addAction("📊  Toggle Spectrogram").triggered.connect(_sgram_mod.toggle_sgram)

    # Spectrogram sub-menus
    cm_sub      = analyze_menu.addMenu("  Colormap")
    clim_sub    = analyze_menu.addMenu("  Color Scale")
    nperseg_sub = analyze_menu.addMenu("  FFT Window Size")
    winfunc_sub = analyze_menu.addMenu("  Window Function")
    for sub in (cm_sub, clim_sub, nperseg_sub, winfunc_sub):
        _themed(sub, _menu_ss)

    cm_grp = QActionGroup(cm_sub)
    cm_grp.setExclusive(True)
    for cn in ('viridis', 'plasma', 'inferno', 'magma', 'hot', 'turbo'):
        a = cm_sub.addAction(cn)
        a.setCheckable(True); a.setChecked(cn == _st._sgram_cmname[0]); a.setData(cn)
        cm_grp.addAction(a)
    def _on_cm(action):
        _st._sgram_cmname[0] = action.data(); _sgram_mod._update_spectrogram()
    cm_grp.triggered.connect(_on_cm)

    clim_grp = QActionGroup(clim_sub)
    clim_grp.setExclusive(True)
    for cl, ck in [("Auto  (5–99 pct)", "auto"),
                   ("Wide  (1–99.9 pct)", "wide"),
                   ("Narrow (20–95 pct)", "narrow")]:
        a = clim_sub.addAction(cl)
        a.setCheckable(True); a.setChecked(ck == _st._sgram_clim[0]); a.setData(ck)
        clim_grp.addAction(a)
    def _on_clim(action):
        _st._sgram_clim[0] = action.data(); _sgram_mod._update_spectrogram()
    clim_grp.triggered.connect(_on_clim)

    nperseg_grp = QActionGroup(nperseg_sub)
    nperseg_grp.setExclusive(True)
    for np_val in (64, 128, 256, 512, 1024):
        a = nperseg_sub.addAction(f"{np_val} samples")
        a.setCheckable(True); a.setChecked(np_val == _st._sgram_nperseg[0]); a.setData(np_val)
        nperseg_grp.addAction(a)
    def _on_nperseg(action):
        _st._sgram_nperseg[0] = action.data(); _sgram_mod._update_spectrogram()
    nperseg_grp.triggered.connect(_on_nperseg)

    winfunc_grp = QActionGroup(winfunc_sub)
    winfunc_grp.setExclusive(True)
    for wf, wl in [('hann', 'Hann'), ('blackman', 'Blackman'),
                   ('boxcar', 'Boxcar (none)'), ('flattop', 'Flat-top')]:
        a = winfunc_sub.addAction(wl)
        a.setCheckable(True); a.setChecked(wf == _st._sgram_winfunc[0]); a.setData(wf)
        winfunc_grp.addAction(a)
    def _on_winfunc(action):
        _st._sgram_winfunc[0] = action.data(); _sgram_mod._update_spectrogram()
    winfunc_grp.triggered.connect(_on_winfunc)

    analyze_menu.addSeparator()
    analyze_menu.addAction("🗺  Map…").triggered.connect(
        lambda: _lazy("map_dialog", "map_dialog")())
    analyze_menu.addAction("🎯  FK…").triggered.connect(
        lambda: _lazy("fk_dialog", "fk_dialog")())
    analyze_menu.addAction("📈  FK Trend…").triggered.connect(
        lambda: _lazy("fk_trend_dialog", "fk_trend_dialog")())
    analyze_menu.addAction("📉  PSD…").triggered.connect(
        lambda: _lazy("psd_dialog", "psd_dialog")())
    analyze_menu.addAction("🌀  Polarization (3C Seismic)…").triggered.connect(
        lambda: _lazy("polarization_dialog", "polarization_dialog")())
    analyze_menu.addAction("🎯  3C Polarization Ring…").triggered.connect(
        lambda: _lazy("pol3c_ring_dialog", "pol3c_ring_dialog")())
    analyze_menu.addAction("🏐  Compute Focal Mechanism…").triggered.connect(
        lambda: _lazy("first_motion_dialog", "first_motion_dialog")())
    analyze_menu.addAction("🕸️ Array Analysis (Infrasound)…").triggered.connect(
        lambda: _lazy("array_analysis_dialog", "array_analysis_dialog")())
    analyze_menu.addAction("📐  Magnitude (mb)…").triggered.connect(
        lambda: _lazy("magnitude_dialog", "magnitude_dialog")())
    analyze_menu.addAction("🔗  Correlate…").triggered.connect(
        lambda: _lazy("correlate_dialog", "correlate_dialog")())
    # Picks sub-menu (wired after _lazy_top is defined at module level below)
    picks_menu = analyze_menu.addMenu("  Picks")
    picks_menu.addAction("Toggle pick mode  [p]").triggered.connect(
        _lazy_top("picks", "toggle_pick_mode"))
    picks_menu.addAction("Show/hide picks").triggered.connect(
        _lazy_top("picks", "toggle_picks_visible"))
    picks_menu.addAction("Show/hide unassociated picks").triggered.connect(
        _lazy_top("picks", "toggle_unassoc_visible"))
    picks_menu.addAction("Pick table…").triggered.connect(
        lambda: _lazy("pick_table_dialog", "pick_table_dialog")())
    picks_menu.addAction("Undo last pick  [Ctrl+Z]").triggered.connect(
        _lazy_top("picks", "undo_pick"))
    picks_menu.addSeparator()
    def _toggle_auto_assoc_menu():
        if _st.state.get("orid") is None:
            _canvas.set_status("Set an origin first (Origin button or Set Event dialog)")
            return
        cur = _st.state.get("auto_associate", False)
        _st.state["auto_associate"] = not cur
        _canvas.set_status(
            f"Auto-associate {'ON' if not cur else 'OFF'}"
            f" (ORID:{_st.state['orid']})")
    picks_menu.addAction("Auto-Associate  [a]").triggered.connect(
        _toggle_auto_assoc_menu)
    picks_menu.addAction("AutoPick").triggered.connect(
        lambda: _lazy("autopick", "run_autopick")())
    picks_menu.addAction("AutoAmp").triggered.connect(
        lambda: _lazy("autoamp", "run_autoamp")())
    picks_menu.addSeparator()
    picks_menu.addAction("Show uncertainty bands  [w]").triggered.connect(
        _lazy_top("picks", "toggle_show_deltim"))

    # Location sub-menu
    loc_menu = analyze_menu.addMenu("  Location")
    loc_menu.addAction("Locate Event…").triggered.connect(
        lambda: _lazy("location_dialog", "location_dialog")())
    loc_menu.addSeparator()
    loc_menu.addAction("Fetch More Data for Event…").triggered.connect(
        lambda: _fetch_more_data_for_event())

    def _fetch_more_data_for_event():
        """Open FDSN dialog pre-filled with bulletin stations that don't
        already have waveforms loaded for the active origin."""
        orid = _st.state.get("orid")
        if orid is None:
            _canvas.set_status("No active origin — Load Event first.")
            return
        db = _st._db[0]
        assocs = db.get_associated_picks(orid)
        if not assocs:
            _canvas.set_status(f"ORID:{orid} has no associated arrivals.")
            return

        # Stations from bulletin arrivals
        bulletin_stas = sorted(set(
            str(a.get('sta', '')).strip() for a in assocs
            if str(a.get('sta', '')).strip()
        ))
        # Stations already loaded
        loaded_stas = set(
            tr.stats.station for tr in _st.state.get("unique_traces", [])
        )
        # Stations NOT yet loaded
        missing = [s for s in bulletin_stas if s not in loaded_stas]

        if not missing:
            _canvas.set_status(
                f"All {len(bulletin_stas)} bulletin stations already loaded.")
            return

        o_time = _st.state.get("event_time")
        if o_time is None:
            return
        from obspy import UTCDateTime as _UTC2
        t0 = _UTC2(float(o_time)) - 120
        t1 = _UTC2(float(o_time)) + 600

        _canvas.set_status(
            f"{len(missing)} stations not yet loaded — opening FDSN…")
        from .dialogs.fdsn_dialog import download_data_dialog
        download_data_dialog(
            prefill_station=','.join(missing[:50]),
            prefill_start=str(t0)[:19],
            prefill_end=str(t1)[:19],
        )

    # ── Filter presets combo ───────────────────────────────────────────────────
    ctrl_layout.addStretch()

    _combo_ss = lambda: (
        f"QComboBox {{ background:{theme.get('BG_INPUT')};"
        f" color:{theme.fg_for('BG_INPUT')};"
        f" border:0.5px solid {theme.get('OUTLINE')};"
        f" border-radius:3px; padding:2px 4px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')};"
        f" color:{theme.fg_for('BG_INPUT')}; }}"
    )
    preset_combo = QComboBox()
    preset_combo.setToolTip(
        "Filter presets — selecting one fills Low/High and applies it.\n"
        "\"No filter\" removes the filter (from the selected traces if any,\n"
        "otherwise from all).  Edit presets via ⚙ Settings.")
    preset_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    _themed(preset_combo, _combo_ss)
    preset_combo.setFont(QFont("Arial", 12))
    _float_shadow(preset_combo)
    for name, lo, hi in _presets:
        preset_combo.addItem(name)
    _st._preset_combo[0] = preset_combo

    def _on_preset_selected(idx):
        if 0 <= idx < len(_presets):
            name, lo, hi = _presets[idx]
            if lo == 0 and hi == 0:
                sel = _st.state.get("selected_traces", set())
                if sel:
                    # Explicit per-slot "no filter" override for the selected
                    # traces — popping the override instead would silently
                    # revert them to the GLOBAL filter, not to unfiltered.
                    for sid in sel:
                        _st._slot_filter[sid] = (0.0, 0.0)
                    _st.state["cache"] = {
                        k: v for k, v in _st.state["cache"].items()
                        if k[0] not in sel}
                    # Re-apply the last scale mode (unfiltered amplitudes differ)
                    if _st.state.get("_last_scale_mode") == "equalize":
                        _st.state["_pending_equalize_waveforms"] = True
                    else:
                        _st.state["_pending_scale_waveforms"] = True
                    from .plot.canvas import set_status, redraw
                    set_status(f"Filter removed from {len(sel)} selected trace(s)")
                    redraw()
                else:
                    # Global: remove all filters
                    _st._slot_filter.clear()
                    from .actions import set_filter
                    set_filter(0, 0)
                return
            if lo is not None:
                fmin_e = _st.state.get("_fmin_entry")
                fmax_e = _st.state.get("_fmax_entry")
                if fmin_e:
                    fmin_e.setText(str(lo))
                if fmax_e:
                    fmax_e.setText(str(hi))
                _apply_filter()
    preset_combo.currentIndexChanged.connect(_on_preset_selected)

    # Filter group widget
    filter_group = QWidget()
    filter_group.setObjectName("filter_group")
    filter_group.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    # ID selector — a selector-less stylesheet would cascade the border onto
    # every child widget (labels included).
    _themed(filter_group, lambda: (
        f"QWidget#filter_group {{ background:{theme.get('BG_PANEL')};"
        f" border:0.5px solid {theme.get('OUTLINE')}; border-radius:4px; }}"))
    fg = QHBoxLayout(filter_group)
    fg.setContentsMargins(6, 2, 6, 2)
    fg.setSpacing(4)

    fg.addWidget(preset_combo)
    fg.addWidget(_sep())
    fg.addWidget(_lbl("Low:", size=12))
    fmin_entry = _entry("0.5", 4)
    fmin_entry.setToolTip("Filter low corner (Hz).\n"
                          "Blank or 0 with High set = low-pass.")
    _st.state["_fmin_entry"] = fmin_entry
    fg.addWidget(fmin_entry)
    fg.addWidget(_lbl("High (Hz):", size=12))
    fmax_entry = _entry("5.0", 4)
    fmax_entry.setToolTip("Filter high corner (Hz).\n"
                          "Blank or 0 with Low set = high-pass.\n"
                          "Must stay below the slowest trace's Nyquist.")
    _st.state["_fmax_entry"] = fmax_entry
    fg.addWidget(fmax_entry)
    fg.addWidget(_sep())

    fg.addWidget(_lbl("Poles:", size=11))
    poles_spin = QSpinBox()
    poles_spin.setToolTip("Butterworth filter poles (order).")
    poles_spin.setRange(1, 10); poles_spin.setValue(4)
    _themed(poles_spin, lambda: (
        f"QSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for('BG_INPUT')};"
        f"border:0.5px solid {theme.get('OUTLINE')};"
        f"border-radius:3px;padding:2px;}}"))
    poles_spin.setFont(QFont("Arial", 11)); poles_spin.setFixedWidth(45)
    _float_shadow(poles_spin)
    _st.state["_filter_poles"] = poles_spin
    fg.addWidget(poles_spin)

    causal_cb = QCheckBox("Causal")
    causal_cb.setChecked(False)
    _themed(causal_cb, lambda: (
        f"QCheckBox{{color:{theme.get('FG_DIM')}; background:transparent;}}"))
    causal_cb.setFont(QFont("Arial", 11))
    causal_cb.setToolTip("Checked = causal (one-pass, introduces phase shift)\n"
                         "Unchecked = zero-phase (two-pass, no phase shift)")
    _st.state["_filter_causal"] = causal_cb
    fg.addWidget(causal_cb)

    fg.addWidget(_sep())
    fg.addWidget(_btn("Apply", "ACCENT", _apply_filter, bold=False, size=12,
                      tip="Apply the Low/High/Poles/Causal settings.\n"
                          "With traces selected, filters only those;\n"
                          "otherwise filters all traces."))
    fg.addWidget(_btn("⚙ Settings", "BG_INPUT", _manage_presets, bold=False, size=12,
                      tip="Add, edit or remove filter presets."))
    ctrl_layout.addWidget(filter_group)

    # ── Toolbar row 2 ─────────────────────────────────────────────────────────
    ctrl2_widget = QWidget()
    _themed(ctrl2_widget, lambda: f"background:{theme.get('BG_PANEL')};")
    ctrl2_layout = QHBoxLayout(ctrl2_widget)
    ctrl2_layout.setContentsMargins(8, 4, 8, 4)
    ctrl2_layout.setSpacing(8)

    autopick_btn = _btn("🤖 AutoPick", "BG_INPUT",
                        lambda: _lazy("autopick", "run_autopick")(),
                        bold=False, size=11)
    autopick_btn.setToolTip(
        "Batch auto-picker for the loaded origin: multi-band STA/LTA with\n"
        "an adaptive median + k·MAD threshold from a 600 s pre-arrival\n"
        "noise window, AIC onset refinement on the winning band.  Writes\n"
        "arrival + assoc rows (auth='AutoPick'); analyst picks are never\n"
        "touched.  Scope (phases, existing-pick policy) is confirmed in an\n"
        "up-front dialog; limit stations by selecting traces first.")
    ctrl2_layout.addWidget(autopick_btn)

    autoamp_btn = _btn("⚡ AutoAmp", "BG_INPUT",
                       lambda: _lazy("autoamp", "run_autoamp")(),
                       bold=False, size=11)
    autoamp_btn.setToolTip(
        "Batch-measure every amplitude type GWV recognizes (A5/2, Vmax,\n"
        "WA, PGV, Ad — infrasound: Ap, Arms) on every arrival associated\n"
        "with any origin in the database.  Windows/bands per method and\n"
        "per station/channel are set in gwv/data/amplitudes.json.")
    ctrl2_layout.addWidget(autoamp_btn)

    ctrl2_layout.addStretch()
    ctrl2_layout.addWidget(_lbl("Visible lanes:", size=11))

    lanes_combo = QComboBox()
    lanes_combo.setToolTip(
        "Number of trace lanes shown at once — scroll for the rest.\n"
        "Amplitude scale labels are hidden above 20 lanes.")
    _themed(lanes_combo, _combo_ss)
    lanes_combo.setFont(QFont("Arial", 12))
    _float_shadow(lanes_combo)
    for v in _lane_options(MAX_VISIBLE_LANES):
        lanes_combo.addItem(str(v))
    _st._lanes_combo[0] = lanes_combo
    _sync_lanes_combo(_st.VISIBLE_LANES)
    lanes_combo.currentIndexChanged.connect(_on_lanes_changed)
    ctrl2_layout.addWidget(lanes_combo)

    # Relative Amp → Full Extent: one common fixed width so the row reads
    # as a consistent cluster (narrow padding so "Normalize Amp" still fits).
    # NOTE: content width, set through the stylesheet (fix_w) — plain
    # setFixedWidth() is silently overridden by the QSS min-width on polish.
    _W2 = 96

    def _btn2(text, fn, tip):
        return _btn(text, "BG_INPUT", fn, bold=False, size=11, tip=tip,
                    narrow=True, fix_w=_W2)

    ctrl2_layout.addWidget(_sep())
    ctrl2_layout.addWidget(_btn2(
        "Relative Amp", _lazy_top("plot.cursors", "scale_waveforms"),
        "Scale all traces to a common amplitude scale —\n"
        "true relative amplitudes across lanes."))
    ctrl2_layout.addWidget(_btn2(
        "Normalize Amp", _lazy_top("plot.cursors", "equalize_waveforms"),
        "Normalize each trace to its own peak —\n"
        "equal apparent height in every lane."))

    ctrl2_layout.addWidget(_sep())
    aplus_btn = _btn2(
        "Amp +", _cursors.amp_up, "Increase trace amplitude scaling.")
    aminus_btn = _btn2(
        "Amp −", _cursors.amp_down, "Decrease trace amplitude scaling.")
    zin_btn = _btn2(
        "Horiz 🔍 +", _lazy_top("plot.cursors", "zoom_in"),
        "Zoom in on the time axis (halve the visible span).")
    zout_btn = _btn2(
        "Horiz 🔍 −", _lazy_top("plot.cursors", "zoom_out"),
        "Zoom out on the time axis (double the visible span).")
    zoom_btn = _btn2("◼ Box Zoom", _cursors.toggle_zoom_mode,
                     "Toggle box-zoom mode: drag a rectangle to zoom.\n"
                     "Lanes snap to whole rows.")
    _st._zoom_btn[0] = zoom_btn
    for _b in (aplus_btn, aminus_btn, zin_btn, zout_btn, zoom_btn):
        ctrl2_layout.addWidget(_b)

    ctrl2_layout.addWidget(_sep())
    extent_btn = _btn2(
        "Trace Extent", _canvas.zoom_to_selected_extent,
        "Zoom the time axis to the selected trace(s)' full extent.\n"
        "Select a lane first (Cmd/Ctrl-click for several).  Shortcut: T")
    home_btn = _btn2(
        "⌂ Full Extent", _cursors.zoom_home,
        "Reset zoom to the full time range and lane view.")
    for _b in (extent_btn, home_btn):
        ctrl2_layout.addWidget(_b)

    # ── PlotWidget ────────────────────────────────────────────────────────────
    date_axis = pg.DateAxisItem(orientation='bottom')
    date_axis.utcOffset = 0
    date_axis.setStyle(tickFont=QFont("Arial", 12), tickLength=4)

    left_axis = _MultiLineLeftAxis(orientation='left')
    _st._left_ax[0] = left_axis

    plot_widget = pg.PlotWidget(
        viewBox=_WheelViewBox(),
        axisItems={'bottom': date_axis, 'left': left_axis},
    )
    plot_widget.setMenuEnabled(False)

    left_axis.setStyle(tickFont=QFont("Arial", 10), tickLength=0)
    left_axis.setWidth(0)
    plot_widget.getAxis('bottom').setStyle(tickFont=QFont("Arial", 12), tickLength=4)
    plot_widget.hideAxis('top')
    plot_widget.hideAxis('right')
    # Background, axis pens/labels: theme-driven — see _apply_plot_chrome below

    _st.state["canvas"] = plot_widget

    # Filter state is now drawn per-lane by the info ruler paintEvent

    # ── Info ruler ────────────────────────────────────────────────────────────
    info_ruler = _InfoRuler(plot_widget)
    _st.state["_info_ruler"] = info_ruler
    plot_widget.getViewBox().sigYRangeChanged.connect(lambda *_: info_ruler.update())

    # Wire the zoom/range handlers HERE, not only in build_figure() — on a
    # project restore the equalize path runs refresh_traces() (creating
    # placeholder line items) before _finish_load's redraw(), so redraw skips
    # build_figure and the handlers were never connected for the session
    # (box zoom lane snap and re-decimation silently dead until a filter
    # change or sort happened to call build_figure).  build_figure's
    # disconnect/reconnect pair stays balanced, so this never double-fires.
    plot_widget.getViewBox().sigXRangeChanged.connect(_canvas._on_xrange_changed)
    plot_widget.getViewBox().sigYRangeChanged.connect(_canvas._on_yrange_changed)

    # Dwell tooltip: trace identity / wfid / wftag ORID / arrivals
    from .plot.cursors import install_hover_info
    install_hover_info(plot_widget)

    # ── Scrollbar ─────────────────────────────────────────────────────────────
    vscroll = QScrollBar(Qt.Orientation.Vertical)
    _themed(vscroll, lambda: f"""
        QScrollBar:vertical {{
            background: {theme.get('BG_PANEL')}; width: 14px; border: none; margin: 0px;
        }}
        QScrollBar::handle:vertical {{
            background: {theme.get('SCROLLBAR_HANDLE')}; min-height: 24px; border-radius: 7px; margin: 2px;
        }}
        QScrollBar::handle:vertical:hover {{ background: {theme.get('SCROLLBAR_HANDLE_HOVER')}; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
    """)
    vscroll.setRange(0, 0)
    vscroll.setEnabled(False)
    _st._vscroll[0] = vscroll
    vscroll.valueChanged.connect(_canvas._on_scrollbar_moved)

    # Horizontal (time) scrollbar — pans the view window within the full
    # data span, live.  Thumb synced from sigXRangeChanged in _canvas.
    hscroll = QScrollBar(Qt.Orientation.Horizontal)
    _themed(hscroll, lambda: f"""
        QScrollBar:horizontal {{
            background: {theme.get('BG_PANEL')}; height: 14px; border: none; margin: 0px;
        }}
        QScrollBar::handle:horizontal {{
            background: {theme.get('SCROLLBAR_HANDLE')}; min-width: 24px; border-radius: 7px; margin: 2px;
        }}
        QScrollBar::handle:horizontal:hover {{ background: {theme.get('SCROLLBAR_HANDLE_HOVER')}; }}
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}
        QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: none; }}
    """)
    hscroll.setRange(0, 0)
    hscroll.setEnabled(False)
    _st._hscroll[0] = hscroll
    hscroll.valueChanged.connect(_canvas._on_hscrollbar_moved)
    plot_widget.getViewBox().sigXRangeChanged.connect(
        _canvas._update_hscrollbar)

    # ── Plot row layout ───────────────────────────────────────────────────────
    plot_row = QWidget()
    _themed(plot_row, lambda: f"background:{theme.get('BG_CANVAS')};")
    plot_row_layout = QHBoxLayout(plot_row)
    plot_row_layout.setContentsMargins(0, 0, 0, 0)
    plot_row_layout.setSpacing(0)
    plot_row_layout.addWidget(info_ruler)
    # Plot + time scrollbar stacked, so the bar spans exactly the plot width
    # (not the ruler or the vertical bar).
    plot_col = QWidget()
    _themed(plot_col, lambda: f"background:{theme.get('BG_CANVAS')};")
    plot_col_layout = QVBoxLayout(plot_col)
    plot_col_layout.setContentsMargins(0, 0, 0, 0)
    plot_col_layout.setSpacing(0)
    plot_col_layout.addWidget(plot_widget, stretch=1)
    plot_col_layout.addWidget(hscroll)
    plot_row_layout.addWidget(plot_col, stretch=1)
    plot_row_layout.addWidget(vscroll)

    # ── Event bar (horizontal origin selector) ──────────────────────────────
    from .widgets.event_bar import EventBar
    _event_bar = EventBar()
    _st._event_bar[0] = _event_bar

    # Assemble main layout: toolbar1 / toolbar2 / event_bar / plot_row / sgram / status
    main_layout.addWidget(ctrl_widget)
    main_layout.addWidget(ctrl2_widget)
    main_layout.addWidget(_event_bar)
    main_layout.addWidget(plot_row, stretch=1)

    # ── Spectrogram panel ─────────────────────────────────────────────────────
    sgram_panel = _DetachablePanel()
    _themed(sgram_panel, lambda: f"background:{theme.get('BG_CANVAS')};")
    # Capture name used when panel is detached into its own window
    # (while docked it is captured as part of the main window)
    _export.install_capture(sgram_panel, "spectrogram")
    sgram_panel.setFixedHeight(220)
    sgram_panel_layout = QVBoxLayout(sgram_panel)
    sgram_panel_layout.setContentsMargins(0, 0, 0, 0)
    sgram_panel_layout.setSpacing(0)
    _st._sgram_panel[0] = sgram_panel

    sgram_hdr = QWidget()
    _themed(sgram_hdr, lambda: f"background:{theme.get('BG_PANEL')};")
    sgram_hdr_layout = QHBoxLayout(sgram_hdr)
    sgram_hdr_layout.setContentsMargins(0, 0, 0, 0)
    sgram_hdr_layout.setSpacing(0)

    sgram_title_lbl = QLabel("Spectrogram  ·  load files and open spectrogram to begin")
    _themed(sgram_title_lbl,
            lambda: f"color:{theme.get('FG_DIM')}; padding:2px 6px;")
    sgram_title_lbl.setFont(QFont("Arial", 12))
    sgram_hdr_layout.addWidget(sgram_title_lbl, stretch=1)
    _st._sgram_title[0] = sgram_title_lbl

    # ── Y-limit (frequency) spinners ─────────────────────────────────────────
    sgram_ylo_lbl = QLabel("Freq (Hz):")
    _themed(sgram_ylo_lbl, lambda: f"color:{theme.get('FG_DIM')}; padding:0px 4px;")
    sgram_ylo_lbl.setFont(QFont("Arial", 11))
    sgram_hdr_layout.addWidget(sgram_ylo_lbl)

    def _sgram_spin(tip):
        sp = QDoubleSpinBox()
        sp.setRange(0.0, 1e6); sp.setDecimals(1); sp.setValue(0.0)
        sp.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        sp.setToolTip(tip)
        _themed(sp, lambda: (
            f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.fg_for('BG_INPUT')};"
            f"border:0.5px solid {theme.get('OUTLINE')};"
            f"border-radius:3px;padding:1px 3px;}}"))
        sp.setFont(QFont("Arial", 11)); sp.setFixedWidth(60); sp.setFixedHeight(20)
        return _float_shadow(sp)

    sgram_ylo = _sgram_spin("Lower frequency limit (Hz)")
    sgram_yhi = _sgram_spin("Upper frequency limit (Hz) — 0 = full band")
    sgram_hdr_layout.addWidget(sgram_ylo)
    dash_lbl = QLabel("–")
    _themed(dash_lbl, lambda: f"color:{theme.get('FG_DIM')}; padding:0px 2px;")
    sgram_hdr_layout.addWidget(dash_lbl)
    sgram_hdr_layout.addWidget(sgram_yhi)

    sgram_yapply = QPushButton("Apply")
    sgram_yapply.setToolTip("Apply frequency-axis limits (0 – 0 = full band)")
    _themed(sgram_yapply, lambda: (
        f"background:{theme.get('BG_INPUT')}; color:{theme.fg_for('BG_INPUT')};"
        f" border:0.5px solid {theme.get('OUTLINE')}; border-radius:3px;"
        " padding:1px 8px;"))
    sgram_yapply.setFont(QFont("Arial", 11)); sgram_yapply.setFixedHeight(20)
    _float_shadow(sgram_yapply)

    def _sgram_apply_ylim():
        lo, hi = sgram_ylo.value(), sgram_yhi.value()
        _st._sgram_ylim[0] = (lo, hi) if hi > lo else None   # hi<=lo → full band
        from .plot import spectrogram as _sg
        _sg._update_spectrogram()
    sgram_yapply.clicked.connect(_sgram_apply_ylim)
    for sp in (sgram_ylo, sgram_yhi):
        sp.lineEdit().returnPressed.connect(_sgram_apply_ylim)  # Enter applies
    sgram_hdr_layout.addWidget(sgram_yapply)
    sgram_hdr_layout.addSpacing(8)

    sgram_detach_btn = QPushButton("⧉")
    sgram_detach_btn.setToolTip("Detach to floating window")
    _themed(sgram_detach_btn, lambda: (
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DISABLED')};"
        " border:none; padding:2px 8px;"))
    sgram_detach_btn.setFont(QFont("Arial", 12))
    sgram_detach_btn.clicked.connect(
        lambda: sgram_panel.detach("Geophysical Waveform Viewer — Spectrogram", 1000, 320))
    _float_shadow(sgram_detach_btn)
    sgram_hdr_layout.addWidget(sgram_detach_btn)
    sgram_panel_layout.addWidget(sgram_hdr)

    sgram_date_axis = pg.DateAxisItem(orientation='bottom')
    sgram_date_axis.utcOffset = 0
    sgram_date_axis.setStyle(tickFont=QFont("Arial", 12), tickLength=4)

    sgram_pw = pg.PlotWidget(axisItems={'bottom': sgram_date_axis})
    sgram_pw.setMenuEnabled(False)
    sgram_pw.hideAxis('top')
    sgram_pw.hideAxis('right')
    for side in ('left', 'bottom'):
        sgram_pw.getAxis(side).setStyle(tickFont=QFont("Arial", 12))
    _st._sgram_pw[0] = sgram_pw

    # Theme-driven plot chrome for both pyqtgraph widgets (initial + toggle)
    def _apply_plot_chrome(_n=None):
        bgc  = theme.get("BG_CANVAS")
        apen = theme.get("AXIS_PEN")
        atxt = theme.get("AXIS_TEXT")
        plot_widget.setBackground(bgc)
        for side, col in [('left', apen), ('bottom', apen),
                          ('top', bgc), ('right', bgc)]:
            plot_widget.getAxis(side).setPen(pg.mkPen(col))
            plot_widget.getAxis(side).setTextPen(pg.mkPen(atxt))
        plot_widget.setLabel('bottom', 'UTC Time', color=atxt, size='10pt')
        sgram_pw.setBackground(bgc)
        sgram_pw.setLabel('left',   'Frequency', units='Hz', color=atxt, size='9pt')
        sgram_pw.setLabel('bottom', 'UTC Time',              color=atxt, size='9pt')
        for side in ('left', 'bottom'):
            sgram_pw.getAxis(side).setPen(pg.mkPen(apen))
            sgram_pw.getAxis(side).setTextPen(pg.mkPen(atxt))
    _apply_plot_chrome()
    theme.bus.changed.connect(_apply_plot_chrome)

    sgram_image = pg.ImageItem()
    sgram_image.setColorMap(pg.colormap.get('viridis'))
    sgram_pw.addItem(sgram_image)
    _st._sgram_image[0] = sgram_image

    sgram_panel_layout.addWidget(sgram_pw, stretch=1)
    sgram_panel.setVisible(False)
    main_layout.addWidget(sgram_panel)
    sgram_panel.set_home(main_layout, index=3, fixed_h=220)

    # ── Status bar ────────────────────────────────────────────────────────────
    status_row = QWidget()
    _themed(status_row, lambda: f"background:{theme.get('BG_PANEL')};")
    status_row.setFixedHeight(24)
    status_row_layout = QHBoxLayout(status_row)
    status_row_layout.setContentsMargins(0, 0, 0, 0)
    status_row_layout.setSpacing(0)

    status_lbl = QLabel(
        "Data->Download or Click Load Project/Load Files to begin.    GWV reads SAC/CSS/miniSeed.    Saves data in CSS.kbcore format.")
    _themed(status_lbl, lambda: (
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};"
        " padding:3px 6px;"))
    status_lbl.setFont(QFont("Arial", 12))
    status_row_layout.addWidget(status_lbl, stretch=1)
    _st.state["_status_label"] = status_lbl

    # Brand watermark — Sweet Gothic Serif, first letter of each word larger
    _brand = QLabel()
    _brand.setTextFormat(Qt.TextFormat.RichText)
    _brand.setText(
        "<span style=\"font-family:'Palatino Linotype',Palatino,'URW Palladio L',serif;"">"
        "<span style=\"font-size:15px;\">G</span>"
        "<span style=\"font-size:11px;\">EOPHYSICAL&nbsp;</span>"
        "<span style=\"font-size:15px;\">W</span>"
        "<span style=\"font-size:11px;\">AVEFORM&nbsp;</span>"
        "<span style=\"font-size:15px;\">V</span>"
        "<span style=\"font-size:11px;\">IEWER</span>"
        "</span>"
    )
    _themed(_brand, lambda: "color:rgba(220,200,160,0.35); padding-right:10px;")
    _brand.setFixedHeight(24)
    status_row_layout.addWidget(_brand)

    main_layout.addWidget(status_row)

    # ── Cross-thread signal connections ───────────────────────────────────────
    sigs.status.connect(_canvas.set_status)
    sigs.refresh.connect(_canvas.refresh_traces)
    sigs.loaded.connect(_canvas._finish_load)
    sigs.loaded.connect(lambda _: _check_metadata_on_load())
    sigs.err.connect(_canvas.set_status)
    sigs.coast.connect(lambda: _lazy_call("map_dialog", "_draw_coastline"))
    sigs.marble.connect(lambda: _lazy_call("map_dialog", "_apply_marble_background"))
    def _on_inv_loaded(inv):
        _before = [f"{n.code}.{s.code}" for n in (_st._inventory[0] or []) for s in n]
        _new_stas = [f"{n.code}.{s.code}" for n in inv for s in n]
        # Always merge — merge_inventory dedups exact channel epochs itself
        # (so the FDSN worker's pre-merge re-emit is harmless) AND upgrades
        # response-less epochs in place.  Skipping when the station codes
        # were already present dropped later level=response fetches for
        # stations whose waveform download fell back to level=channel, and
        # PSD response removal then failed for every epoch.
        if _st._inventory[0] is None:
            _st._inventory[0] = inv
        else:
            from .dsp import merge_inventory as _mi
            _st._inventory[0] = _mi(_st._inventory[0], inv)
        _after = [f"{n.code}.{s.code}" for n in (_st._inventory[0] or []) for s in n]
        if _const.DEBUG:
            print(f"\n  [INV] _on_inv_loaded: before={_before} new={_new_stas}"
                  f" after={_after}")
        # Flush sensor/instrument tables from the fresh inventory — rows go
        # to whatever DB is active (temp or project); response XML files are
        # written only when a project is open (else backfilled at save).
        try:
            _db = _st._db[0]
            if _db is not None:
                _allowed = set()
                try:
                    _allowed = {(r['sta'], r['chan'])
                                for r in _db.get_wfdisc_rows()}
                except Exception:
                    pass
                _allowed |= {(tr.stats.station, tr.stats.channel)
                             for tr in _st.state.get("unique_traces") or []}
                if _allowed:
                    _proj = _st._project[0]
                    _n = _db.populate_instrument_sensor_from_inventory(
                        inv,
                        _proj.path if _proj is not None else None,
                        allowed_sta_chans=_allowed,
                        tombstones=_st.state.get("_sensor_tombstones") or None)
                    if _n:
                        print(f"  [INV] sensor/instrument: {_n} new sensor "
                              f"row(s) from inventory")
        except Exception as _pe:
            print(f"  [INV] sensor/instrument populate failed: {_pe}")
        # sitechan orientation (hang/vang/edepth) from the same StationXML —
        # SAC-derived rows have none (3C rotation, first motions need it)
        try:
            _db = _st._db[0]
            if _db is not None:
                _chg = _db.fill_sitechan_from_inventory(
                    inv, _st.state.get("unique_traces") or [])
                if _chg:
                    print(f"  [INV] sitechan: {len(_chg)} row(s) updated from "
                          f"StationXML: {'; '.join(_chg[:6])}"
                          + (" …" if len(_chg) > 6 else ""))
        except Exception as _se:
            print(f"  [INV] sitechan orientation fill failed: {_se}")
        # If response removal is active, cached traces may have been processed
        # without inventory (inventory wasn't available yet).  Invalidate those
        # stale entries so process_trace re-runs with the new inventory.
        # _resp_peaks is NOT cleared here — process_trace updates it per-station
        # as each trace reprocesses, avoiding the ruler-flash.
        if _st.state.get("remove_response"):
            _n_before = len(_st.state["cache"])
            # k[3] = per-station remove_response bool (see dsp._mk_cache_key).
            # (Was k[4] — resp_output string, always truthy — which wiped the
            # ENTIRE cache on every inventory load with response removal on.)
            _st.state["cache"] = {k: v for k, v in _st.state["cache"].items()
                                   if not k[3]}
            # Same-key data changes for resp-active traces once they reprocess
            # with the new inventory — their memoized peaks are stale too.
            _st._trace_peaks = {sid: v for sid, v in _st._trace_peaks.items()
                                if not v[0][3]}
            _n_after = len(_st.state["cache"])
            if _const.DEBUG:
                print(f"  [INV] cache: cleared {_n_before-_n_after} entries with remove_resp=True"
                      f"  ({_n_after} remain)  processing={_st.state.get('processing')}")
            from .plot.canvas import redraw
            redraw()
    sigs.inv_loaded.connect(_on_inv_loaded)

    # ── Domain signal connections ─────────────────────────────────────────────
    # traces_changed: anything that needs to know when the trace list changes.
    # Future components (TauP, correlation, magnitude) connect here.
    def _on_traces_changed(mode):
        _update_lanes_combo()
        # Re-apply whichever scaling mode was last active — deleting/copying
        # lanes must not silently flip a normalized view back to relative.
        from .plot.cursors import scale_waveforms, equalize_waveforms
        if _st.state.get("_last_scale_mode") == "equalize":
            equalize_waveforms()
        else:
            scale_waveforms()

    sigs.traces_changed.connect(_on_traces_changed)

    # filter_changed: the single subscriber that reacts to a band change —
    # the new band invalidates the cache key, so re-scale and redraw.
    # Future dialogs (filter summary panel, FK band defaults) also connect here.
    def _on_filter_changed():
        _st._trace_scales.clear()
        # Global band change: every cache key changes, so all peak memos are
        # stale by key anyway — clear them so the dict doesn't grow.
        _st._trace_peaks.clear()
        _st.state["cache"] = {}
        # Re-apply whichever scaling mode was last active.
        # Use a one-shot flag that refresh_traces consumes after the
        # first full cache cycle completes — prevents infinite reprocessing.
        _mode = _st.state.get("_last_scale_mode", "relative")
        if _mode == "equalize":
            _st.state["_pending_equalize_waveforms"] = True
        else:
            _st.state["_pending_scale_waveforms"] = True
        from .plot.canvas import build_figure, redraw, _refresh_picks
        # Keep the analyst's scroll position — filtering mid-review must not
        # jump the view back to the top lanes.
        build_figure(preserve_scroll=True)
        redraw()
        # Picks were cleared by build_figure; with scroll preserved the
        # scrollbar no longer moves, so redraw them explicitly.
        _refresh_picks()

    sigs.filter_changed.connect(_on_filter_changed)

    # origin_changed: the single subscriber that makes an origin change fully
    # visible — re-sort lanes by distance, retitle, redraw, update the map.
    # Mutators (event dialog, FDSN dialog, SAC headers, metadata table) only
    # set state and emit; they never patch the display directly.
    def _on_origin_changed():
        # _on_load sets _skip_origin_sort when it has already sorted,
        # reordered, and will call redraw() itself after this handler returns.
        _skip = _st.state.get("_skip_origin_sort", False)
        if not _skip:
            try:
                if _st.state["unique_traces"] and _st.state["event_lat"] is not None:
                    from .dsp import get_distance
                    # Sort IN PLACE — _finish_load holds an alias to this list.
                    _st.state["unique_traces"].sort(
                        key=lambda tr: (get_distance(tr), tr.stats.station))
            except Exception as e:
                _dbg(1, f"app._on_origin_changed swallowed: {e}")
        # Invalidate cached association map so picks re-color on redraw
        try:
            from .picks import invalidate_assoc_map
            invalidate_assoc_map()
        except Exception:
            pass
        try:
            from .plot.canvas import _update_title, _refresh_picks
            _update_title()
            if not _skip:
                from .plot.canvas import redraw
                redraw()
            _refresh_picks()   # re-resolve pick lanes + re-color after origin change
        except Exception as e:
            _dbg(1, f"app._on_origin_changed swallowed: {e}")
        try:
            from .dialogs.map_dialog import update_map, \
                _refresh_solutions_table
            update_map()
            _refresh_solutions_table()   # Δ/° → orid columns track the origin
        except Exception as e:
            _dbg(1, f"app._on_origin_changed swallowed: {e}")

    sigs.origin_changed.connect(_on_origin_changed)

    # wfdisc_changed: reload ALL metadata dialog tabs so cascade deletes are
    # immediately visible across every table, not just Wfdisc.
    def _on_wfdisc_changed():
        try:
            from .dialogs.metadata_dialog import _dlg_ref
            dlg = _dlg_ref[0]
            if dlg is not None and hasattr(dlg, '_meta_tabs'):
                for tab in dlg._meta_tabs:
                    try:
                        tab._load()
                    except Exception:
                        pass
        except Exception as e:
            _dbg(1, f"app._on_wfdisc_changed swallowed: {e}")

    sigs.wfdisc_changed.connect(_on_wfdisc_changed)

    # arrivals_changed: picks are drawn inline by _place_pick/_delete_pick,
    # but arrivals can also be deleted elsewhere (CSS Metadata cascade
    # deletes) — sync_canvas_picks() removes markers whose arid is gone.
    # It is removal-only, so it never wipes inline slot_id assignments the
    # way a full load_db_picks() reload would on pure duplicates.
    def _on_arrivals_changed():
        try:
            from .picks import sync_canvas_picks
            sync_canvas_picks()
        except Exception as e:
            _dbg(1, f"app._on_arrivals_changed swallowed: {e}")

    sigs.arrivals_changed.connect(_on_arrivals_changed)

    # Predicted arrivals: recompute on origin/trace changes (connected AFTER
    # _on_origin_changed so the distance re-sort has already happened);
    # worker results return on predicts_done (queued to the GUI thread).
    sigs.origin_changed.connect(_event_bar.refresh)
    sigs.origin_changed.connect(_pred.recompute)
    sigs.traces_changed.connect(_pred.recompute)
    sigs.predicts_done.connect(_pred._on_predicts_done)

    # ── Keyboard shortcuts ────────────────────────────────────────────────────
    from PySide6.QtGui import QShortcut
    QShortcut(QKeySequence('l'), win).activated.connect(_cursors.toggle_ref_line)
    QShortcut(QKeySequence('d'), win).activated.connect(_cursors.toggle_dual_cursor)
    QShortcut(QKeySequence('c'), win).activated.connect(_cursors.toggle_crosshair)
    QShortcut(QKeySequence('+'), win).activated.connect(_cursors.amp_up)
    QShortcut(QKeySequence('-'), win).activated.connect(_cursors.amp_down)
    QShortcut(QKeySequence('='), win).activated.connect(_cursors.amp_up)
    # Pick mode
    QShortcut(QKeySequence('p'), win).activated.connect(
        _lazy_top("picks", "toggle_pick_mode"))
    # Pick undo
    QShortcut(QKeySequence('Ctrl+Z'), win).activated.connect(
        _lazy_top("picks", "undo_pick"))
    # Auto-associate toggle
    def _toggle_auto_assoc():
        if _st.state.get("orid") is None:
            _canvas.set_status("Set an origin first (Origin button or Set Event dialog)")
            return
        cur = _st.state.get("auto_associate", False)
        _st.state["auto_associate"] = not cur
        _canvas.set_status(
            f"Auto-associate {'ON' if not cur else 'OFF'}"
            f" (ORID:{_st.state['orid']})")
    QShortcut(QKeySequence('a'), win).activated.connect(_toggle_auto_assoc)
    # Deltim uncertainty band toggle
    QShortcut(QKeySequence('w'), win).activated.connect(
        _lazy_top("picks", "toggle_show_deltim"))

    # Predicted-arrival phase selector pop-up
    QShortcut(QKeySequence('k'), win).activated.connect(
        _lazy("predictions_dialog", "predictions_dialog"))

    # Hi-res screen capture (Ctrl+Shift+S, app-wide: captures the
    # active window — main window, any dialog, or a detached panel)
    _export.install_capture(win, "waveforms")
    _export.install_app_capture(win)

    # 'f' cycles through the filter preset list (wraps back to "No Filter")
    def _cycle_preset():
        combo = _st._preset_combo[0]
        if combo is None or combo.count() == 0:
            return
        combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())
    QShortcut(QKeySequence('f'), win).activated.connect(_cycle_preset)

    # Trace selection: 'x' deletes selected traces from view, Esc clears,
    # Shift+Up/Down extends selection one lane at a time
    QShortcut(QKeySequence('x'), win).activated.connect(
        _canvas.delete_selected_traces)
    # Shift+C copies the single selected trace into a new lane
    QShortcut(QKeySequence('Shift+C'), win).activated.connect(
        _canvas.copy_selected_trace)
    # 't' zooms x/y to the selected trace(s)' full extent
    QShortcut(QKeySequence('t'), win).activated.connect(
        _canvas.zoom_to_selected_extent)
    QShortcut(QKeySequence('Escape'), win).activated.connect(
        _canvas.clear_trace_selection)
    QShortcut(QKeySequence('Shift+Up'), win).activated.connect(
        _canvas.shift_select_up)
    QShortcut(QKeySequence('Shift+Down'), win).activated.connect(
        _canvas.shift_select_down)

    win.show()
    sys.exit(app.exec())


# ── Lazy dialog helpers ───────────────────────────────────────────────────────

def _lazy(module_name, func_name):
    """Return a no-arg callable that imports and calls dialogs.<module>.<func>."""
    def _call():
        import importlib
        mod = importlib.import_module(f".dialogs.{module_name}", package="gwv")
        getattr(mod, func_name)()
    return _call


def _lazy_call(module_name, func_name):
    """Immediately import and call dialogs.<module>.<func>."""
    import importlib
    try:
        mod = importlib.import_module(f".dialogs.{module_name}", package="gwv")
        getattr(mod, func_name)()
    except Exception as e:
        print(f"  _lazy_call {module_name}.{func_name}: {e}")


def _lazy_top(module_name, func_name):
    """Return a no-arg callable that imports and calls gwv.<module>.<func>."""
    def _call():
        import importlib
        try:
            mod = importlib.import_module(f".{module_name}", package="gwv")
            getattr(mod, func_name)()
        except Exception as e:
            print(f"  _lazy_top {module_name}.{func_name}: {e}")
    return _call
