# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/calib_check_dialog.py — CSS calibration consistency check.

Compares each wfdisc row's calib (at its calper) against the calibration
implied by the sensor + instrument tables (ncalib × calratio, carried to
calper through the response shape).  Mismatches are listed; for each
sensor epoch the analyst chooses which value is right:

  Keep tables     — leave sensor.calratio as is (wfdisc.calib is ignored).
  Use wfdisc.calib — set sensor.calratio so the tables reproduce the
                     recorded calib, then rebuild that channel's response.

Nothing is written until Apply.
"""

from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from obspy import UTCDateTime

from .. import state as _st
from .. import theme

_KEEP = "Keep tables (ncalib × calratio)"
_USE  = "Use wfdisc.calib"


def calib_check_dialog():
    db = _st._db[0]
    if db is None:
        from ..plot.canvas import set_status
        set_status("No database open — nothing to check.")
        return

    from ..analysis.css_response import (
        check_wfdisc_calib, refresh_css_responses)

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — CSS Calibration Check")
    dlg.resize(900, 420)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    font = QFont("Arial", 11)

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(6)

    intro = QLabel(
        "wfdisc.calib is the calibration recorded for each waveform segment; "
        "GWV builds CSS responses from instrument.ncalib × sensor.calratio. "
        "They should agree. Where they don't, choose which is right for each "
        "sensor epoch. \"Use wfdisc.calib\" updates sensor.calratio so the "
        "tables reproduce the recorded value.")
    intro.setWordWrap(True)
    intro.setFont(font)
    intro.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    outer.addWidget(intro)

    cols = ["Station", "Chan", "Sensor epoch start", "Rows", "Tables calib",
            "wfdisc.calib", "Ratio", "Action"]
    tbl = QTableWidget()
    tbl.setColumnCount(len(cols))
    tbl.setHorizontalHeaderLabels(cols)
    tbl.setFont(font)
    tbl.verticalHeader().setVisible(False)
    tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_TABLE')}; "
        f"  color:{theme.get('FG_TEXT')}; border:none; "
        f"  gridline-color:{theme.get('BORDER')}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"  color:{theme.get('FG_DIM')}; border:none; padding:2px 4px; }}")
    outer.addWidget(tbl, stretch=1)

    status = QLabel("")
    status.setFont(font)
    status.setWordWrap(True)
    outer.addWidget(status)

    btn_row = QHBoxLayout()
    recheck_btn = QPushButton("Re-check")
    apply_btn = QPushButton("Apply")
    close_btn = QPushButton("Close")
    for b in (recheck_btn, apply_btn, close_btn):
        b.setFont(font)
        b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:4px 14px;")
    apply_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; "
        f"border:none; padding:4px 14px;")
    btn_row.addWidget(recheck_btn)
    btn_row.addWidget(apply_btn)
    btn_row.addStretch()
    btn_row.addWidget(close_btn)
    outer.addLayout(btn_row)

    _rows = []      # mismatch dicts, parallel to table rows
    _combos = []

    def _fmt(v):
        return f"{v:.6g}"

    def _populate():
        _rows.clear(); _combos.clear()
        stats = {}
        found = check_wfdisc_calib(db, stats=stats)
        tbl.setRowCount(len(found))
        for i, m in enumerate(found):
            _rows.append(m)
            try:
                t_str = str(UTCDateTime(m['sensor_time']))[:19]
            except Exception:
                t_str = str(m['sensor_time'])
            calibs = (_fmt(m['calib_min']) if m['calib_min'] == m['calib_max']
                      else f"{_fmt(m['calib_min'])} – {_fmt(m['calib_max'])}")
            ratio = (f"{m['ratio_min']:.4f}" if m['consistent']
                     else f"{m['ratio_min']:.4f} – {m['ratio_max']:.4f}")
            vals = [m['sta'], m['chan'], t_str,
                    f"{m['n_mismatch']}/{m['n_rows']}",
                    _fmt(m['tables_calib']), calibs, ratio]
            for j, v in enumerate(vals):
                tbl.setItem(i, j, QTableWidgetItem(str(v)))
            cb = QComboBox()
            cb.setFont(font)
            cb.addItem(_KEEP)
            if m['consistent']:
                cb.addItem(_USE)
                cb.setToolTip(
                    f"Use wfdisc.calib sets sensor.calratio "
                    f"{m['calratio']:.6g} → {m['new_calratio']:.6g}.")
            else:
                cb.setToolTip(
                    "wfdisc.calib varies within this sensor epoch, so one\n"
                    "calratio cannot match every row.  Split the sensor\n"
                    "epoch in the Sensor table to resolve it.")
            tbl.setCellWidget(i, 7, cb)
            _combos.append(cb)
        if found:
            status.setText(
                f"{len(found)} sensor epoch(s) where wfdisc.calib disagrees "
                "with ncalib × calratio.")
        elif stats.get('checked', 0) == 0:
            status.setText(
                "Nothing to compare: no wfdisc row with a real calib has a "
                "matching sensor + instrument response"
                + (f" ({stats['skipped']} row(s) carry calib 1.0 or ≤ 0 — "
                   "the uncalibrated placeholder)." if stats.get('skipped')
                   else "."))
        else:
            status.setText(
                f"No mismatches: all {stats['checked']} calibrated wfdisc "
                "row(s) agree with ncalib × calratio (within 2%)."
                + (f"  {stats['skipped']} placeholder row(s) "
                   "(calib 1.0 or ≤ 0) skipped." if stats.get('skipped')
                   else ""))
        apply_btn.setEnabled(bool(found))

    def _apply():
        changed = []
        for m, cb in zip(_rows, _combos):
            if cb.currentText() != _USE:
                continue
            ok = db.update_sensor(m['sta'], m['chan'], m['sensor_time'],
                                  {'calratio': float(m['new_calratio'])})
            if ok:
                changed.append((m['sta'], m['chan'], m['sensor_time']))
        if not changed:
            status.setText("Nothing changed — every epoch kept its tables.")
            return
        n = refresh_css_responses(db, only=set(changed))
        _populate()
        status.setText(
            f"Updated sensor.calratio for {len(changed)} epoch(s); rebuilt "
            f"{n} channel response(s). Recompute any PSDs or amplitudes "
            "made from these channels.")
        try:
            from .metadata_dialog import refresh_meta_tabs
            refresh_meta_tabs({'Sensor'})
        except Exception:
            pass

    recheck_btn.clicked.connect(_populate)
    apply_btn.clicked.connect(_apply)
    close_btn.clicked.connect(dlg.accept)

    _populate()
    dlg.show()
