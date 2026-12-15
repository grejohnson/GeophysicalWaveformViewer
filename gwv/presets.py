# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
presets.py — Filter preset persistence and management dialog.
"""
from gwv.constants import dbg as _dbg
import os
import json

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QWidget,
    QListWidget, QLineEdit, QPushButton,
)
from PySide6.QtGui import QFont

from .constants import _PRESET_FILE, _DEFAULT_PRESETS
from . import state as _st
from . import theme


# ── Preset list (module-level, mutated by _manage_presets) ───────────────────
_presets = []


def _load_presets():
    if os.path.exists(_PRESET_FILE):
        try:
            with open(_PRESET_FILE) as f:
                return json.load(f)
        except Exception as e:
            _dbg(1, f"presets._load_presets swallowed: {e}")
    return [[n, lo, hi] for n, lo, hi in _DEFAULT_PRESETS]


def _save_presets(presets):
    os.makedirs(os.path.dirname(_PRESET_FILE), exist_ok=True)
    with open(_PRESET_FILE, "w") as f:
        json.dump(presets, f, indent=2)


def init_presets():
    """Load presets from disk.  Call once during app startup."""
    _presets[:] = _load_presets()
    # Always ensure "No Filter" is the first entry (not persisted to disk)
    if not _presets or _presets[0][0] != "No Filter":
        _presets.insert(0, ["No Filter", 0, 0])


def _manage_presets():
    win = _st.main_window[0]
    dlg = QDialog(win)
    dlg.setWindowTitle("Manage Filter Presets")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.resize(340, 320)
    layout = QVBoxLayout(dlg)

    lst = QListWidget()
    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    lst.setStyleSheet(f"background:{_in_bg}; color:{_in_fg}; border:none;")
    lst.setFont(QFont("Arial", 12))
    for name, lo, hi in _presets:
        if lo is not None:
            lst.addItem(f"{name}  [{lo}–{hi} Hz]")
    layout.addWidget(lst)

    add_row = QWidget()
    add_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    ar = QHBoxLayout(add_row); ar.setContentsMargins(0, 0, 0, 0)
    _edit_ss = f"background:{_in_bg}; color:{_in_fg}; border:none; padding:2px;"
    name_e = QLineEdit(); name_e.setPlaceholderText("Name")
    name_e.setStyleSheet(_edit_ss)
    lo_e = QLineEdit(); lo_e.setPlaceholderText("Low Hz"); lo_e.setFixedWidth(60)
    lo_e.setStyleSheet(_edit_ss)
    hi_e = QLineEdit(); hi_e.setPlaceholderText("High Hz"); hi_e.setFixedWidth(60)
    hi_e.setStyleSheet(_edit_ss)
    ar.addWidget(name_e); ar.addWidget(lo_e); ar.addWidget(hi_e)
    layout.addWidget(add_row)

    btn_row = QWidget()
    btn_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    br = QHBoxLayout(btn_row); br.setContentsMargins(0, 0, 0, 0)

    combo = _st._preset_combo[0]

    def do_add():
        try:
            n  = name_e.text().strip()
            lo = float(lo_e.text())
            hi = float(hi_e.text())
            if not n or lo <= 0 or hi <= lo:
                return
            _presets.insert(-1, [n, lo, hi])
            lst.addItem(f"{n}  [{lo}–{hi} Hz]")
            if combo is not None:
                combo.insertItem(combo.count() - 1, n)
            _save_presets(_presets)
        except Exception as e:
            _dbg(1, f"presets.do_add swallowed: {e}")

    def do_delete():
        row = lst.currentRow()
        if row < 0:
            return
        lst.takeItem(row)
        _presets.pop(row)
        if combo is not None:
            combo.removeItem(row)
        _save_presets(_presets)

    _ok_bg = theme.get("SUCCESS")
    add_btn = QPushButton("Add")
    add_btn.setStyleSheet(
        f"background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; "
        f"border:none; padding:4px 10px;")
    add_btn.clicked.connect(do_add)
    _del_bg = theme.get("DANGER")
    del_btn = QPushButton("Delete")
    del_btn.setStyleSheet(
        f"background:{_del_bg}; color:{theme.fg_for(_del_bg)}; "
        f"border:none; padding:4px 10px;")
    del_btn.clicked.connect(do_delete)
    close_btn = QPushButton("Close")
    close_btn.setStyleSheet(
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 10px;")
    close_btn.clicked.connect(dlg.accept)
    br.addWidget(add_btn); br.addWidget(del_btn); br.addWidget(close_btn)
    layout.addWidget(btn_row)
    dlg.exec()
