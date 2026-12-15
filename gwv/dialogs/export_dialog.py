# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/export_dialog.py — Export CSS Tables.

Data ▸ Export CSS Tables…: write the session database out as CSS 3.0 /
KB Core fixed-width flat files (<basename>.origin, .arrival, .detection,
…) readable by SeaTools and other CSS/CD1.1 tools.  Per-table checkboxes
(prechecked when non-empty), basename + output-directory picker.
"""
import os

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)

from .. import state as _st
from .. import theme
from ..analysis.css_export import TABLE_ORDER, write_table
from ..constants import dbg as _dbg


def _table_getters(db) -> dict:
    """table name → zero-arg callable returning row dicts."""
    return {
        'site':       db.get_all_sites,
        'sitechan':   db.get_all_sitechans,
        'sensor':     db.get_all_sensors,
        'instrument': db.get_all_instruments,
        'wfdisc':     db.get_wfdisc_rows,
        'wftag':      db.get_wftags,
        'origin':     db.get_origins,
        'origerr':    db.get_all_origerr,
        'event':      db.get_all_events,
        'arrival':    db.get_all_arrivals,
        'assoc':      db.get_all_assoc,
        'detection':  db.get_all_detections,
        'netmag':     db.get_all_netmag,
        'stamag':     db.get_all_stamag,
        'amplitude':  db.get_all_amplitude,
    }


def export_css_dialog():
    """Data ▸ Export CSS Tables… — the full flow."""
    from ..plot.canvas import set_status
    win = _st.main_window[0]
    db = _st._db[0]
    if db is None:
        QMessageBox.information(win, "Export CSS Tables",
                                "No database in this session.")
        return

    # Exported files carry real chanid links, not -1
    try:
        db.fill_chanids()
    except Exception as exc:
        _dbg(1, f"export: chanid fill-in failed: {exc}")
    getters = _table_getters(db)
    rows_by_table = {}
    for t in TABLE_ORDER:
        try:
            rows_by_table[t] = getters[t]()
        except Exception as e:
            _dbg(1, f"css export read {t} swallowed: {e}")
            rows_by_table[t] = []

    dlg = QDialog(win)
    dlg.setWindowTitle("Export CSS Tables")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    v = QVBoxLayout(dlg)

    hdr = QLabel("Write checked tables as CSS 3.0 / KB Core fixed-width "
                 "flat files:  <directory>/<basename>.<table>")
    hdr.setFont(QFont("Arial", 11))
    hdr.setWordWrap(True)
    v.addWidget(hdr)

    # Per-table checkboxes with row counts, three columns
    grid = QGridLayout()
    checks = {}
    ncols = 3
    for i, t in enumerate(TABLE_ORDER):
        n = len(rows_by_table[t])
        cb = QCheckBox(f"{t}  ({n})")
        cb.setChecked(n > 0)
        cb.setEnabled(n > 0)
        checks[t] = cb
        grid.addWidget(cb, i // ncols, i % ncols)
    v.addLayout(grid)

    ab = QHBoxLayout()
    all_btn = QPushButton("All")
    none_btn = QPushButton("None")
    all_btn.clicked.connect(lambda: [c.setChecked(c.isEnabled())
                                     for c in checks.values()])
    none_btn.clicked.connect(lambda: [c.setChecked(False)
                                      for c in checks.values()])
    ab.addWidget(all_btn); ab.addWidget(none_btn); ab.addStretch(1)
    v.addLayout(ab)

    # Basename + directory
    form = QGridLayout()
    form.addWidget(QLabel("Basename:"), 0, 0)
    base_edit = QLineEdit("gwv")
    form.addWidget(base_edit, 0, 1)
    form.addWidget(QLabel("Directory:"), 1, 0)
    dir_edit = QLineEdit(os.getcwd())
    form.addWidget(dir_edit, 1, 1)
    browse = QPushButton("Browse…")

    def _browse():
        d = QFileDialog.getExistingDirectory(dlg, "Output directory",
                                             dir_edit.text())
        if d:
            dir_edit.setText(d)
    browse.clicked.connect(_browse)
    form.addWidget(browse, 1, 2)
    v.addLayout(form)

    btns = QHBoxLayout()
    btns.addStretch(1)
    ok = QPushButton("Export")
    ca = QPushButton("Cancel")
    ok.clicked.connect(dlg.accept)
    ca.clicked.connect(dlg.reject)
    btns.addWidget(ok); btns.addWidget(ca)
    v.addLayout(btns)
    dlg.resize(560, 300)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        set_status("CSS export cancelled")
        return

    base = base_edit.text().strip() or "gwv"
    out_dir = dir_edit.text().strip()
    if not os.path.isdir(out_dir):
        QMessageBox.warning(win, "Export CSS Tables",
                            f"Directory does not exist:\n{out_dir}")
        return
    picked = [t for t in TABLE_ORDER if checks[t].isChecked()]
    if not picked:
        QMessageBox.information(win, "Export CSS Tables",
                                "No tables checked.")
        return

    written, errors = [], []
    for t in picked:
        path = os.path.join(out_dir, f"{base}.{t}")
        try:
            n = write_table(t, rows_by_table[t], path)
            written.append(f"{t} ({n})")
        except Exception as e:
            errors.append(f"{t}: {e}")
    if errors:
        QMessageBox.warning(win, "Export CSS Tables",
                            "Some tables failed:\n  " + "\n  ".join(errors))
    set_status(f"Exported {len(written)} CSS table(s) to {out_dir}: "
               + ", ".join(written))
