# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/predictions_dialog.py — Predicted Arrivals phase selector.

Non-modal pop-up with two phase lists:
  Infrasound — Iw/Is/It waveguide branches, shown either as Kulichkov
               celerity windows or IDC-style range-bin ticks (radio choice).
  Seismic    — every TauP + group-velocity phase individually checkable,
               with the TauP model selectable (iasp91 / ak135 / prem).

Both lists are always enabled — predictions are computed per station and
drawn on every lane regardless of channel type (ground-coupled infrasound
on seismic channels and vice versa are legitimate).
Checkbox changes apply instantly (draw-time filter on the canvas overlay).
Opened from View → Predicted Arrivals… or the 'k' shortcut.
"""
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from .. import state as _st
from .. import theme
from .. import predictions as _pred
from ..signals import connect_until_closed

_dlg_ref = [None]   # single-instance guard

_INFRA_DESC = {
    "Iw": "Iw — Tropospheric  (310–330 m/s)",
    "Is": "Is — Stratospheric (280–320 m/s)",
    "It": "It — Thermospheric (180–300 m/s)",
}


def predictions_dialog():
    # Raise the existing window instead of opening a second one
    if _dlg_ref[0] is not None:
        try:
            _dlg_ref[0].show()
            _dlg_ref[0].raise_()
            _dlg_ref[0].activateWindow()
            return
        except RuntimeError:
            _dlg_ref[0] = None   # C++ object deleted

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Predicted Arrivals")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    def _dlg_qss():
        _panel = theme.get('BG_PANEL')
        _in_bg = theme.get('BG_INPUT')
        _in_fg = theme.fg_for(_in_bg)
        return (
            f"QDialog {{ background:{_panel}; }}"
            f"QLabel {{ color:{theme.get('FG_DIM')}; background:{_panel}; }}"
            f"QCheckBox, QRadioButton {{ color:{theme.get('FG_TEXT')}; background:{_panel}; }}"
            f"QCheckBox:disabled, QRadioButton:disabled {{ color:{theme.get('FG_DISABLED')}; }}"
            "QCheckBox::indicator { width:14px; height:14px; "
            f"  background:{theme.get('FG_TEXT')}; border:1px solid {theme.get('FG_DISABLED')}; border-radius:3px; }}"
            f"QCheckBox::indicator:checked {{ background:{theme.get('ACCENT')}; "
            f"  border:1px solid {theme.get('ACCENT_HOVER')}; }}"
            f"QCheckBox::indicator:disabled {{ background:{theme.get('BORDER')}; }}"
            f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:3px; }}"
            f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; "
            f"  selection-background-color:{theme.get('ACCENT')}; selection-color:{theme.fg_for(theme.get('ACCENT'))}; }}"
            f"QPushButton {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 10px; }}"
        )

    dlg.setStyleSheet(_dlg_qss())
    mono = QFont("Arial", 12)
    bold = QFont("Arial", 12, QFont.Weight.Bold)

    root = QVBoxLayout(dlg)
    root.setContentsMargins(12, 12, 12, 12)
    root.setSpacing(8)

    _warn_lbls = []   # amber notice labels, restyled on theme toggle

    if _st.state["event_time"] is None:
        note = QLabel("No event origin set — predictions appear once an "
                      "origin is defined (Set Event).")
        note.setStyleSheet(
            f"color:{theme.get('WARNING')}; background:{theme.get('BG_PANEL')};")
        note.setWordWrap(True)
        _warn_lbls.append(note)
        root.addWidget(note)

    cols = QHBoxLayout()
    cols.setSpacing(18)
    root.addLayout(cols)

    # ── Infrasound column ─────────────────────────────────────────────────────
    infra_col = QVBoxLayout()
    infra_col.setSpacing(6)
    hdr_i_row = QHBoxLayout()
    hdr_i = QLabel("Infrasound")
    hdr_i.setFont(bold)
    hdr_i.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')};")
    hdr_i_row.addWidget(hdr_i)
    hdr_i_row.addStretch(1)
    _i_all  = QPushButton("All")
    _i_none = QPushButton("None")
    for _b in (_i_all, _i_none):
        _b.setFont(QFont("Arial", 10))
        _b.setFixedWidth(44)
        _b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; color:{theme.get('FG_DIM')}; "
            f"border:none; padding:1px 4px;")
        hdr_i_row.addWidget(_b)
    infra_col.addLayout(hdr_i_row)

    cel_row = QHBoxLayout()
    cel_lbl = QLabel("Celerity model:")
    cel_lbl.setFont(mono)
    cel_row.addWidget(cel_lbl)
    cel_box = QComboBox()
    cel_box.addItems(["Kulichkov celerity windows", "IDC-style range-bin celerities"])
    cel_box.setFont(mono)
    cel_box.setCurrentIndex(0 if _pred.get_mode() == "kulichkov" else 1)
    cel_box.setToolTip(
        "Kulichkov (2000): semi-transparent celerity windows per waveguide\n"
        "(Iw 310\u2013330, Is 280\u2013320, It 180\u2013300 m/s).\n"
        "IDC-style (after Brachet et al., 2010): single-celerity ticks\n"
        "from non-overlapping range bins (330 / 295 / 303 m/s).")
    cel_box.currentIndexChanged.connect(
        lambda idx: _pred.set_mode("kulichkov" if idx == 0 else "idc"))
    cel_row.addWidget(cel_box)
    cel_row.addStretch(1)
    infra_col.addLayout(cel_row)

    infra_cbs = []
    for ph in _pred.INFRA_PHASES:
        cb = QCheckBox(_INFRA_DESC[ph])
        cb.setFont(mono)
        cb.setChecked(_pred.is_phase_enabled(ph))
        cb.toggled.connect(lambda on, p=ph: _pred.set_phase(p, on))
        infra_col.addWidget(cb)
        infra_cbs.append(cb)
    _i_all.clicked.connect(lambda: [cb.setChecked(True) for cb in infra_cbs])
    _i_none.clicked.connect(lambda: [cb.setChecked(False) for cb in infra_cbs])
    infra_col.addStretch(1)

    infra_w = QWidget()
    infra_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    infra_w.setLayout(infra_col)
    cols.addWidget(infra_w)

    # ── Seismic column ────────────────────────────────────────────────────────
    seis_col = QVBoxLayout()
    seis_col.setSpacing(6)
    hdr_s_row = QHBoxLayout()
    hdr_s = QLabel("Seismic")
    hdr_s.setFont(bold)
    hdr_s.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')};")
    hdr_s_row.addWidget(hdr_s)
    hdr_s_row.addStretch(1)
    _s_all  = QPushButton("All")
    _s_none = QPushButton("None")
    for _b in (_s_all, _s_none):
        _b.setFont(QFont("Arial", 10))
        _b.setFixedWidth(44)
        _b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; color:{theme.get('FG_DIM')}; "
            f"border:none; padding:1px 4px;")
        hdr_s_row.addWidget(_b)
    seis_col.addLayout(hdr_s_row)

    model_row = QHBoxLayout()
    model_lbl = QLabel("TauP model:")
    model_lbl.setFont(mono)
    model_row.addWidget(model_lbl)
    from ..widgets.model_combo import VelocityModelCombo
    # Shared model list; the choice is predictions' own (AutoPick uses it too)
    model_box = VelocityModelCombo(
        default=_pred.get_model(),
        origin_fn=lambda: {'lat': _st.state.get("event_lat"),
                           'lon': _st.state.get("event_lon")})
    model_box.set_model(_pred.get_model())
    model_box.setFont(mono)
    model_box.setToolTip(
        "1-D Earth model used for TauP travel-time predictions (and AutoPick):\n"
        "built-ins plus your saved local models.\n"
        "Group-velocity phases (Lg, Rg, ...) are model-independent.")
    model_box.modelChanged.connect(_pred.set_model)
    model_row.addWidget(model_box)
    model_row.addStretch(1)
    seis_col.addLayout(model_row)

    _section_lbls = []

    def _add_phase_section(col, title, phases, ncol=4):
        """Titled checkbox section. Returns the list of created checkboxes."""
        col.addSpacing(8)
        lbl = QLabel(title)
        lbl.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        lbl.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        _section_lbls.append(lbl)
        col.addWidget(lbl)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(8)
        for _c in range(ncol):
            grid.setColumnMinimumWidth(_c, 72)
        cbs = []
        for i, ph in enumerate(phases):
            cb = QCheckBox(ph)
            cb.setFont(mono)
            cb.setChecked(_pred.is_phase_enabled(ph))
            cb.toggled.connect(lambda on, p=ph: _pred.set_phase(p, on))
            grid.addWidget(cb, i // ncol, i % ncol)
            cbs.append(cb)
        col.addLayout(grid)
        return cbs

    seis_cbs = []
    for _gname, _gphases in _pred.SEISMIC_PHASE_GROUPS:
        seis_cbs += _add_phase_section(seis_col, _gname, _gphases)
    _s_all.clicked.connect(lambda: [cb.setChecked(True) for cb in seis_cbs])
    _s_none.clicked.connect(lambda: [cb.setChecked(False) for cb in seis_cbs])
    seis_col.addStretch(1)

    seis_w = QWidget()
    seis_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    seis_w.setLayout(seis_col)
    cols.addWidget(seis_w)

    # ── Close ─────────────────────────────────────────────────────────────────
    btn_row = QHBoxLayout()
    btn_row.addStretch(1)
    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.clicked.connect(dlg.close)
    btn_row.addWidget(close_btn)
    root.addLayout(btn_row)

    # ── Theme restyle (dialog persists open across theme toggles) ────────────
    def _restyle(*_):
        dlg.setStyleSheet(_dlg_qss())
        _panel = theme.get('BG_PANEL')
        for w in _warn_lbls:
            w.setStyleSheet(f"color:{theme.get('WARNING')}; background:{_panel};")
        for h in (hdr_i, hdr_s):
            h.setStyleSheet(f"color:{theme.get('FG_TEXT')}; background:{_panel};")
        for _b in (_i_all, _i_none, _s_all, _s_none):
            _b.setStyleSheet(
                f"background:{theme.get('BG_INPUT')}; color:{theme.get('FG_DIM')}; "
                f"border:none; padding:1px 4px;")
        for lbl in _section_lbls:
            lbl.setStyleSheet(f"color:{theme.get('FG_DIM')}; background:{_panel};")
        for w in (infra_w, seis_w):
            w.setStyleSheet(f"background:{_panel};")

    connect_until_closed(dlg, theme.bus.changed, _restyle)

    def _on_finished(*_):
        _dlg_ref[0] = None
    dlg.finished.connect(_on_finished)

    _dlg_ref[0] = dlg
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
