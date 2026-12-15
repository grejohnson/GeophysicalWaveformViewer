# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/load_summary_dialog.py — Post-load data summary dialog.

Shown automatically after any load that brings in waveform data and/or
companion CSS flat files.  Presents a clean summary of everything loaded
and offers the option to create a new project with this data.
"""

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from .. import state as _st
from .. import theme


def _dlg_ss():
    """Dialog stylesheet, built at open time from the active theme."""
    _bg     = theme.get("BG_CANVAS")
    _bg2    = theme.get("BG_PANEL")
    _bg3    = theme.get("BG_INPUT")
    _fg     = theme.get("FG_TEXT")
    _green  = theme.get("SUCCESS")
    _border = theme.get("BORDER")
    return f"""
QDialog {{
    background: {_bg};
    color: {_fg};
}}
QFrame#card {{
    background: {_bg2};
    border: 1px solid {_border};
    border-radius: 6px;
}}
QLabel {{
    background: transparent;
    color: {_fg};
}}
QPushButton {{
    background: {_bg3};
    color: {_fg};
    border: 1px solid {_border};
    border-radius: 4px;
    padding: 6px 18px;
    min-width: 100px;
}}
QPushButton:hover  {{ background: {_border}; }}
QPushButton:pressed {{ background: {_bg}; }}
QPushButton#primary {{
    background: {_green};
    border-color: {_green};
    color: {theme.fg_for(_green)};
    font-weight: bold;
}}
QPushButton#primary:hover {{ background: {theme.get('SUCCESS_HOVER')}; }}
"""


def _card(layout, title: str, value: str, sub: str = ""):
    """Add a small stat card to *layout*."""
    frame = QFrame()
    frame.setObjectName("card")
    fl = QVBoxLayout(frame)
    fl.setContentsMargins(14, 10, 14, 10)
    fl.setSpacing(2)

    t_lbl = QLabel(title)
    t_lbl.setFont(QFont("Arial", 9))
    t_lbl.setStyleSheet(f"color: {theme.get('FG_DIM')};")

    v_lbl = QLabel(value)
    v_lbl.setFont(QFont("Arial", 18, QFont.Weight.Bold))
    v_lbl.setStyleSheet(f"color: {theme.get('FG_TEXT')};")

    fl.addWidget(t_lbl)
    fl.addWidget(v_lbl)
    if sub:
        s_lbl = QLabel(sub)
        s_lbl.setFont(QFont("Arial", 9))
        s_lbl.setStyleSheet(f"color: {theme.get('FG_DIM')};")
        fl.addWidget(s_lbl)

    layout.addWidget(frame)


def show_load_summary_dialog(n_traces: int, css_summary: dict):
    """
    Build and show a modal summary dialog.

    Parameters
    ----------
    n_traces    : number of unique waveform traces loaded
    css_summary : dict returned by _import_companion_css (may be empty)
    """
    parent = _st.main_window[0]
    dlg = QDialog(parent)
    dlg.setWindowTitle("Data Loaded")
    dlg.setStyleSheet(_dlg_ss())
    dlg.setMinimumWidth(520)
    dlg.setWindowFlags(dlg.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(18, 16, 18, 16)
    outer.setSpacing(12)

    # ── Header ────────────────────────────────────────────────────────────────
    hdr = QLabel("Load Summary")
    hdr.setFont(QFont("Arial", 14, QFont.Weight.Bold))
    hdr.setStyleSheet(f"color: {theme.get('FG_TEXT')};")
    outer.addWidget(hdr)

    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color: {theme.get('BORDER')};")
    outer.addWidget(sep)

    # ── Stat cards ────────────────────────────────────────────────────────────
    cards_row = QHBoxLayout()
    cards_row.setSpacing(8)

    # Waveform card
    traces_sub = ""
    unique = _st.state.get("unique_traces", [])
    if unique:
        t0 = min(tr.stats.starttime for tr in unique)
        t1 = max(tr.stats.endtime   for tr in unique)
        dur_min = (t1 - t0) / 60.0
        traces_sub = (f"{str(t0)[:19]} UTC\n"
                      f"duration  {dur_min:.1f} min")
    _card(cards_row, "Waveform traces", str(n_traces), traces_sub)

    # Arrival card
    n_arr = css_summary.get('arrival', 0)
    if n_arr:
        arr_rows = css_summary.get('arrival_rows', [])
        phases   = sorted({r.get('iphase', '?') for r in arr_rows})
        ph_str   = ", ".join(phases[:6]) + ("…" if len(phases) > 6 else "")
        _card(cards_row, "Arrivals", str(n_arr), ph_str)

    # Origin card
    n_ori = css_summary.get('origin', 0)
    if n_ori:
        ori_rows = css_summary.get('origin_rows', [])
        if ori_rows:
            o = ori_rows[0]
            mag_keys = [k for k in ('mb', 'ms', 'ml') if (o.get(k) or -999) > 0]
            mag_str  = f"M{o[mag_keys[0]]:.1f}" if mag_keys else ""
            ori_sub  = (f"{o.get('lat', 0):.3f}°N  {o.get('lon', 0):.3f}°E\n"
                        f"dep {o.get('depth', 0):.0f} km  {mag_str}").strip()
        else:
            ori_sub = ""
        _card(cards_row, "Origins", str(n_ori), ori_sub)

    # Metadata card
    n_meta = (css_summary.get('site', 0) + css_summary.get('sitechan', 0)
              + css_summary.get('sensor', 0) + css_summary.get('instrument', 0))
    if n_meta:
        meta_parts = []
        for k in ('site', 'sitechan', 'sensor', 'instrument'):
            v = css_summary.get(k, 0)
            if v:
                meta_parts.append(f"{v} {k}")
        # Links the import could not make (details in the console):
        # file ids with no row in this import, or several matching rows
        if css_summary.get('unlinked'):
            meta_parts.append(f"{css_summary['unlinked']} unlinked id(s)")
        if css_summary.get('ambiguous'):
            meta_parts.append(f"{css_summary['ambiguous']} ambiguous link(s)")
        if css_summary.get('skipped'):
            meta_parts.append(f"{css_summary['skipped']} row(s) skipped")
        _card(cards_row, "Metadata rows", str(n_meta), "\n".join(meta_parts))

    outer.addLayout(cards_row)

    # ── Import problems the analyst must see (details in the console) ────────
    _warn = []
    if css_summary.get('import_error'):
        _warn.append("CSS import FAILED and was rolled back — no wfdisc / "
                     "metadata rows from these files were stored (the traces "
                     "still display).\n" + str(css_summary['import_error'])[:300])
    if css_summary.get('no_instrument'):
        _warn.append(f"{css_summary['no_instrument']} sensor(s) have no "
                     "instrument (response) — import the .instrument file "
                     "together with the .sensor file.")
    if css_summary.get('skipped'):
        _warn.append(f"{css_summary['skipped']} row(s) skipped: they refer "
                     "to an id (arid / orid / magid …) that is not in the "
                     "imported files — import a dataset's files together.")
    if _warn:
        wl = QLabel("\n\n".join(_warn))
        wl.setFont(QFont("Arial", 10))
        wl.setWordWrap(True)
        wl.setStyleSheet(
            f"color: {theme.get('FG')}; background: {theme.get('BG_INPUT')}; "
            f"border: 1px solid {theme.get('BORDER')}; border-radius: 4px; "
            f"padding: 8px 12px;")
        outer.addWidget(wl)

    # ── Project state note ────────────────────────────────────────────────────
    has_css = any(css_summary.get(k, 0) for k in
                  ('arrival', 'origin', 'site', 'sitechan'))
    if _st._project[0] is not None:
        note = QLabel(
            f"Data imported into project  \"{_st._project[0].name}\"."
        )
        note.setFont(QFont("Arial", 10))
        note.setStyleSheet(f"color: {theme.get('FG_DIM')};")
        outer.addWidget(note)
    elif has_css:
        note = QLabel(
            "Data imported into session database.\n"
            "Create a project to persist across sessions."
        )
        note.setFont(QFont("Arial", 10))
        note.setStyleSheet(
            f"color: {theme.get('FG_DIM')}; background: {theme.get('BG_INPUT')}; "
            f"border: 1px solid {theme.get('BORDER')}; border-radius: 4px; padding: 8px 12px;"
        )
        note.setWordWrap(True)
        outer.addWidget(note)

    # ── Button row ────────────────────────────────────────────────────────────
    btn_row = QHBoxLayout()
    btn_row.addStretch()

    continue_btn = QPushButton("Continue")
    continue_btn.clicked.connect(dlg.accept)
    btn_row.addWidget(continue_btn)

    if has_css and _st._project[0] is None:
        create_btn = QPushButton("Create Project with this data…")
        create_btn.setObjectName("primary")
        def _create():
            dlg.accept()
            from .project_dialog import new_project_dialog
            new_project_dialog()
        create_btn.clicked.connect(_create)
        btn_row.addWidget(create_btn)

    outer.addLayout(btn_row)

    dlg.exec()
