# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/pick_table_dialog.py — Floating, non-modal table of all current picks.

Displays every pick from _db_picks in a sortable QTableWidget.  Columns cover the
full arrival metadata: type, station, channel, time, phase, uncertainty,
azimuth, slowness, auth, and ARID.

Public entry points
-------------------
pick_table_dialog()     Open (or raise) the floating pick table.
refresh_pick_table()    Force a data refresh from the outside (e.g. after a
                        project open or DB import).

Clicking a row centres the main canvas x-range on that pick's time
(±30 s window).  Table rows are read-only; use the right-click context menu
on the canvas to edit or delete individual picks.
"""

from gwv.constants import dbg as _dbg
import csv

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QTableWidget, QTableWidgetItem,
    QAbstractItemView, QHeaderView, QFileDialog, QSizePolicy,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from obspy import UTCDateTime

from .. import state as _st
from .. import theme


# ── Module-level singleton guard ──────────────────────────────────────────────
_dlg_ref = [None]


def _dialog_ss():
    """Dialog stylesheet, built from the active theme."""
    _bg_window = theme.get("BG_CANVAS")
    _fg        = theme.get("FG_TEXT")
    _fg_dim    = theme.get("FG_DIM")
    _bg_input  = theme.get("BG_INPUT")
    _border    = theme.get("BORDER")
    return f"""
QDialog {{
    background: {_bg_window};
    color: {_fg};
}}
QLabel {{
    color: {_fg_dim};
}}
QPushButton {{
    background: {_bg_input};
    color: {_fg};
    border: none;
    padding: 5px 14px;
    font-size: 12px;
}}
QPushButton:hover {{
    background: {_border};
}}
QPushButton#close_btn {{
    background: {_bg_input};
    color: {_fg};
}}
QPushButton#close_btn:hover {{
    background: {_border};
}}
QTableWidget {{
    background: {theme.get('BG_TABLE')};
    alternate-background-color: {theme.get('BG_ALT_ROW')};
    color: {_fg};
    gridline-color: {_border};
    border: none;
    selection-background-color: {theme.get('ACCENT')};
    selection-color: {_fg};
}}
QHeaderView::section {{
    background: {theme.get('BG_PANEL')};
    color: {_fg_dim};
    border: none;
    border-right: 1px solid {_border};
    border-bottom: 1px solid {_border};
    padding: 4px 6px;
    font-size: 11px;
}}
QScrollBar:vertical, QScrollBar:horizontal {{
    background: {_bg_window};
    width: 10px;
    height: 10px;
}}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: {_border};
    border-radius: 4px;
}}
"""

# ── Column definitions ────────────────────────────────────────────────────────
_COLUMNS = [
    "Type",
    "Station",
    "Channel",
    "Time (UTC)",
    "Phase",
    "Uncertainty (s)",
    "Azimuth (°)",
    "Slowness (s/km)",
    "Auth",
    "ARID",
]

_COL_TYPE        = 0
_COL_STA         = 1
_COL_CHAN        = 2
_COL_TIME        = 3
_COL_PHASE       = 4
_COL_UNC         = 5
_COL_AZ          = 6
_COL_SLOW        = 7
_COL_AUTH        = 8
_COL_ARID        = 9

_JUMP_HALF_WIN = 30.0   # seconds either side of pick when jumping


# ── Internal helpers ──────────────────────────────────────────────────────────

def _fmt_time(epoch) -> str:
    try:
        return str(UTCDateTime(epoch))[:23]
    except Exception:
        return str(epoch)


def _fmt_float(val, sentinel=-1) -> str:
    """Return '—' if val is None or equals sentinel, else a 4-dp string."""
    if val is None:
        return "\u2014"
    try:
        if float(val) == sentinel:
            return "\u2014"
        return f"{float(val):.4f}"
    except (TypeError, ValueError):
        return str(val)


def _make_item(text: str, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter) -> QTableWidgetItem:
    item = QTableWidgetItem(str(text))
    item.setTextAlignment(align)
    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    return item


def _build_rows():
    """
    Return a list of row-tuples, one per pick.
    Each tuple: (pool_label, pick_dict)
    """
    rows = []
    for pick in _st._db_picks:
        rows.append(("DB", pick))
    return rows


# ── Dialog class ──────────────────────────────────────────────────────────────

class _PickTableDialog(QDialog):
    """Non-modal, resizable dialog showing all picks in a sortable table."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Pick Table")
        self.resize(900, 500)
        self.setStyleSheet(_dialog_ss())
        self.setWindowFlags(
            self.windowFlags() | Qt.WindowType.Window
        )

        # ── Layouts ──────────────────────────────────────────────────────────
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header label
        self._hdr_label = QLabel("Pick Table  ·  0 picks  (0 session, 0 database)")
        self._hdr_label.setFont(QFont("Arial", 12, QFont.Weight.Bold))
        self._hdr_label.setStyleSheet(f"color: {theme.get('FG_TEXT')};")
        root.addWidget(self._hdr_label)

        # Table
        self._table = QTableWidget(0, len(_COLUMNS))
        self._table.setHorizontalHeaderLabels(_COLUMNS)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSortingEnabled(True)
        self._table.setFont(QFont("Courier", 10))
        self._table.verticalHeader().setVisible(False)

        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Interactive)
        hh.setStretchLastSection(True)

        # Sensible default column widths
        default_widths = [72, 80, 72, 200, 60, 110, 90, 110, 80, 80]
        for i, w in enumerate(default_widths):
            self._table.setColumnWidth(i, w)

        self._table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        root.addWidget(self._table)

        # Button row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.setToolTip("Re-read picks from session and database pools")
        btn_row.addWidget(self._refresh_btn)

        self._export_btn = QPushButton("Export CSV")
        self._export_btn.setToolTip("Save all visible rows to a CSV file")
        btn_row.addWidget(self._export_btn)

        btn_row.addStretch()

        self._close_btn = QPushButton("Close")
        self._close_btn.setObjectName("close_btn")
        btn_row.addWidget(self._close_btn)

        root.addLayout(btn_row)

        # ── Connections ───────────────────────────────────────────────────────
        self._refresh_btn.clicked.connect(self._populate)
        self._export_btn.clicked.connect(self._export_csv)
        self._close_btn.clicked.connect(self.hide)
        self._table.cellClicked.connect(self._on_row_clicked)

        # Persistent (module-cached) dialog — re-style on theme toggle.
        theme.bus.changed.connect(self._restyle)

        # ── Initial fill ──────────────────────────────────────────────────────
        self._populate()

    def _restyle(self, *_):
        """Re-apply theme-derived styles after a theme toggle."""
        self.setStyleSheet(_dialog_ss())
        self._hdr_label.setStyleSheet(f"color: {theme.get('FG_TEXT')};")
        self._populate()   # refresh per-row type colors

    # ── Data population ───────────────────────────────────────────────────────

    def _populate(self):
        """Repopulate the table from _db_picks."""
        rows = _build_rows()
        n_total = len(_st._db_picks)

        self._hdr_label.setText(
            f"Pick Table  \u00b7  {n_total} pick{'s' if n_total != 1 else ''}"
        )

        # Disable sorting during population to avoid index scrambling
        self._table.setSortingEnabled(False)
        self._table.setRowCount(0)

        for pool_label, pick in rows:
            row_idx = self._table.rowCount()
            self._table.insertRow(row_idx)

            is_db = (pool_label == "DB")
            type_color = theme.qcolor("FG_DB" if is_db else "FG_SESSION")

            # Col 0 — Type
            type_item = _make_item(pool_label)
            type_item.setForeground(type_color)
            self._table.setItem(row_idx, _COL_TYPE, type_item)

            # Col 1 — Station
            self._table.setItem(row_idx, _COL_STA,
                                _make_item(pick.get('sta', '')))

            # Col 2 — Channel
            self._table.setItem(row_idx, _COL_CHAN,
                                _make_item(pick.get('chan', '')))

            # Col 3 — Time (UTC)
            time_val = pick.get('time')
            time_str = _fmt_time(time_val) if time_val is not None else "\u2014"
            time_item = _make_item(time_str)
            # Store raw epoch for click-to-jump
            if time_val is not None:
                time_item.setData(Qt.ItemDataRole.UserRole, float(time_val))
            self._table.setItem(row_idx, _COL_TIME, time_item)

            # Col 4 — Phase
            self._table.setItem(row_idx, _COL_PHASE,
                                _make_item(pick.get('phase', '')))

            # Col 5 — Uncertainty
            unc = pick.get('uncertainty')
            if unc is None:
                unc_str = "\u2014"
            else:
                try:
                    unc_str = f"{float(unc):.3f}" if float(unc) > 0 else "\u2014"
                except (TypeError, ValueError):
                    unc_str = str(unc)
            self._table.setItem(row_idx, _COL_UNC, _make_item(unc_str))

            # Col 6 — Azimuth
            self._table.setItem(row_idx, _COL_AZ,
                                _make_item(_fmt_float(pick.get('azimuth'), sentinel=-1)))

            # Col 7 — Slowness
            self._table.setItem(row_idx, _COL_SLOW,
                                _make_item(_fmt_float(pick.get('slow'), sentinel=-1)))

            # Col 8 — Auth
            self._table.setItem(row_idx, _COL_AUTH,
                                _make_item(pick.get('auth', 'GWV')))

            # Col 9 — ARID
            arid = pick.get('arid')
            arid_str = str(arid) if arid is not None else "\u2014"
            self._table.setItem(row_idx, _COL_ARID, _make_item(arid_str))

        self._table.setSortingEnabled(True)
        self._table.resizeRowsToContents()

    # ── Row click → jump canvas ───────────────────────────────────────────────

    def _on_row_clicked(self, row: int, _col: int):
        """Centre the main canvas x-range on the clicked pick time."""
        time_item = self._table.item(row, _COL_TIME)
        if time_item is None:
            return
        epoch = time_item.data(Qt.ItemDataRole.UserRole)
        if epoch is None:
            return

        canvas = _st.state.get("canvas")
        if canvas is None:
            return

        t0 = epoch - _JUMP_HALF_WIN
        t1 = epoch + _JUMP_HALF_WIN
        try:
            canvas.setXRange(t0, t1, padding=0)
        except Exception as e:
            _dbg(2, f"dialogs.pick_table_dialog._on_row_clicked swallowed: {e}")

    # ── Export CSV ────────────────────────────────────────────────────────────

    def _export_csv(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Pick Table",
            "picks.csv",
            "CSV files (*.csv);;All files (*)",
        )
        if not path:
            return

        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(_COLUMNS)
                for r in range(self._table.rowCount()):
                    row_data = []
                    for c in range(self._table.columnCount()):
                        item = self._table.item(r, c)
                        row_data.append(item.text() if item is not None else "")
                    writer.writerow(row_data)
        except Exception as exc:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(self, "Export Failed", str(exc))

    # ── Close event — hide, don't destroy ────────────────────────────────────

    def closeEvent(self, event):
        self.hide()
        event.ignore()


# ── Public entry points ───────────────────────────────────────────────────────

def pick_table_dialog():
    """Open the pick table dialog, or raise it if already open."""
    if _dlg_ref[0] is not None and not _dlg_ref[0].isHidden():
        _dlg_ref[0].raise_()
        _dlg_ref[0].activateWindow()
        return

    if _dlg_ref[0] is None:
        _dlg_ref[0] = _PickTableDialog(parent=_st.main_window[0])

    _dlg_ref[0].show()
    _dlg_ref[0].raise_()
    _dlg_ref[0].activateWindow()


def refresh_pick_table():
    """Force a data refresh on the pick table if it is currently open."""
    if _dlg_ref[0] is not None:
        _dlg_ref[0]._populate()
