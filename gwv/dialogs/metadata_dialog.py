# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/metadata_dialog.py — CSS metadata table viewer and inline editor.

Presents a non-modal tabbed dialog with four CSS 3.0 tables:
  Site | Sitechan | Sensor | Instrument

Each tab shows all rows from the corresponding DB table in a QTableWidget.
Cells are inline-editable; changes are validated on commit and immediately
persisted via the appropriate GWVDatabase update_* method.  Rows can be added
(with sensible defaults) or deleted (after confirmation).  A Reload button
re-fetches data from the DB at any time.

Validation rules
----------------
- lat          : float in [-90, 90]
- lon          : float in [-180, 180]
- ondate       : integer YYYYDDD > 0
- offdate      : integer, either -1 (open) or YYYYDDD > ondate for this row
- refsta       : if non-empty, must be present in the site table
- Required fields (sta, chan, ondate) cannot be blank

Invalid cells are highlighted in red (theme token BG_INVALID) and block DB writes until
corrected.  A status message is emitted via set_status() on every successful
or failed save attempt.

Entry point
-----------
Call metadata_dialog() to open the dialog (or raise it if already open).
A module-level _dlg_ref = [None] list prevents duplicate instances.
"""

from __future__ import annotations

from gwv.constants import dbg as _dbg

from datetime import datetime
from typing import Any

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtCore import Qt

from .. import state as _st
from .. import theme
from ..plot.canvas import set_status


# ── Module-level dialog reference (prevents duplicate instances) ──────────────
_dlg_ref: list[QDialog | None] = [None]


class _NumSortItem(QTableWidgetItem):
    """Table item that sorts numerically when both cells parse as numbers.

    Plain QTableWidgetItems compare as strings, so an orid column sorted
    1, 10, 11, …, 19, 2, 20, … — CSS tables are overwhelmingly numeric,
    fall back to string comparison only when either side isn't a number.
    """
    def __lt__(self, other):
        a, b = self.text(), other.text()
        try:
            return float(a) < float(b)
        except (ValueError, TypeError):
            # NOT super().__lt__ — PySide6 dispatches that back into this
            # override (infinite recursion); compare the texts directly.
            return a < b


# ── Column definitions ────────────────────────────────────────────────────────

_SITE_COLS = [
    "sta", "ondate", "offdate", "lat", "lon", "elev",
    "staname", "statype", "refsta", "dnorth", "deast",
]

_SITECHAN_COLS = [
    "sta", "chan", "ondate", "chanid", "offdate",
    "ctype", "edepth", "hang", "vang", "descrip",
]

_SENSOR_COLS = [
    "sta", "chan", "time", "endtime", "inid",
    "chanid", "jdate", "calratio", "calper", "tshift", "instant",
]

_INSTRUMENT_COLS = [
    "inid", "insname", "instype", "band", "digital",
    "samprate", "ncalib", "ncalper", "dir", "dfile", "rsptype",
]

_WFDISC_COLS = [
    "sta", "chan", "time", "wfid", "chanid", "jdate", "endtime",
    "nsamp", "samprate", "calib", "calper",
    "instype", "segtype", "datatype", "clip",
    "dir", "dfile", "foff", "commid",
]

_ARRIVAL_COLS = [
    "sta", "time", "arid", "jdate", "stassid", "chanid", "chan",
    "iphase", "stype", "deltim", "azimuth", "delaz", "slow", "delslo",
    "ema", "rect", "amp", "per", "logat", "clip", "fm", "snr", "qual",
    "auth", "commid",
]

_ORIGIN_COLS = [
    "lat", "lon", "depth", "time", "orid", "evid", "jdate",
    "nass", "ndef", "ndp", "grn", "srn", "etype", "depdp", "dtype",
    "mb", "mbid", "ms", "msid", "ml", "mlid", "algorithm", "auth", "commid",
]

_EVENT_COLS = [
    "evid", "evname", "prefor", "auth", "commid",
]

_NETMAG_COLS = [
    "magid", "net", "orid", "evid", "magtype", "nsta",
    "magnitude", "uncertainty", "auth", "commid",
]

_STAMAG_COLS = [
    "magid", "ampid", "sta", "arid", "orid", "evid", "phase",
    "delta", "magtype", "magnitude", "uncertainty", "magres",
    "magdef", "mmodel", "auth", "commid",
]

_AMPLITUDE_COLS = [
    "ampid", "arid", "parid", "chan", "amp", "per", "snr",
    "amptime", "time", "duration", "deltaf", "amptype", "units",
    "clip", "inarrival", "auth",
]

_ASSOC_COLS = [
    "arid", "orid", "sta", "phase", "belief", "delta", "seaz", "esaz",
    "timeres", "timedef", "azres", "azdef", "slores", "slodef", "emares",
    "wgt", "vmodel", "commid",
]

_ORIGERR_COLS = [
    "orid", "sxx", "syy", "szz", "stt", "sxy", "sxz", "syz",
    "stx", "sty", "stz", "sdobs", "smajax", "sminax", "strike",
    "sdepth", "stime", "conf", "commid",
]

_WFTAG_COLS = ["tagname", "tagid", "wfid"]

_DETECTION_COLS = [
    "srcid", "tagname", "sta", "chan", "time", "arid",
    "state", "filter", "snr",
]

# ── Sensible defaults for new rows ────────────────────────────────────────────

def _today_jdate() -> int:
    """Return today as a CSS YYYYDDD integer."""
    return int(datetime.utcnow().strftime("%Y%j"))


_SITE_DEFAULTS: dict[str, Any] = {
    "sta": "NEW",
    "ondate": _today_jdate(),
    "offdate": -1,
    "lat": 0.0,
    "lon": 0.0,
    "elev": 0.0,
    "staname": "-",
    "statype": "ss",
    "refsta": "-",
    "dnorth": 0.0,
    "deast": 0.0,
}

_SITECHAN_DEFAULTS: dict[str, Any] = {
    "sta": "NEW",
    "chan": "BHZ",
    "ondate": _today_jdate(),
    "chanid": -1,
    "offdate": -1,
    "ctype": "n",
    "edepth": 0.0,
    "hang": -1.0,
    "vang": 0.0,
    "descrip": "-",
}

_SENSOR_DEFAULTS: dict[str, Any] = {
    "sta": "NEW",
    "chan": "BHZ",
    "time": -9999999999.999,
    "endtime": 9999999999.999,
    "inid": -1,
    "chanid": -1,
    "jdate": _today_jdate(),
    "calratio": 1.0,
    "calper": -1.0,
    "tshift": 0.0,
    "instant": "y",
}

_INSTRUMENT_DEFAULTS: dict[str, Any] = {
    "inid": -1,
    "insname": "NEW",
    "instype": "-",
    "band": "-",
    "digital": "y",
    "samprate": 100.0,
    "ncalib": 1.0,
    "ncalper": -1.0,
    "dir": "-",
    "dfile": "-",
    "rsptype": "-",
}

_WFDISC_DEFAULTS: dict[str, Any] = {
    "sta":      "NEW",
    "chan":     "BHZ",
    "time":     -9999999999.999,
    "wfid":     -1,
    "chanid":   -1,
    "jdate":    0,
    "endtime":  9999999999.999,
    "nsamp":    0,
    "samprate": 100.0,
    "calib":    1.0,
    "calper":   -1.0,
    "instype":  "-",
    "segtype":  "o",
    "datatype": "sac",
    "clip":     "n",
    "dir":      "-",
    "dfile":    "-",
    "foff":     0,
    "commid":   -1,
}

_ARRIVAL_DEFAULTS: dict[str, Any] = {
    "sta": "NEW",
    "time": 0.0,
    "arid": -1,
    "jdate": _today_jdate(),
    "stassid": -1,
    "chanid": -1,
    "chan": "-",
    "iphase": "P",
    "stype": "-",
    "deltim": -1.0,
    "azimuth": -1.0,
    "delaz": -1.0,
    "slow": -1.0,
    "delslo": -1.0,
    "ema": -1.0,
    "rect": -1.0,
    "amp": -1.0,
    "per": -1.0,
    "logat": -999.0,
    "clip": "n",
    "fm": "-",
    "snr": -1.0,
    "qual": "-",
    "auth": "analyst",
    "commid": -1,
}

_ORIGIN_DEFAULTS: dict[str, Any] = {
    "lat": 0.0,
    "lon": 0.0,
    "depth": 0.0,
    "time": 0.0,
    "orid": -1,
    "evid": -1,
    "jdate": _today_jdate(),
    "nass": -1,
    "ndef": -1,
    "ndp": -1,
    "grn": -1,
    "srn": -1,
    "etype": "-",
    "depdp": -999.0,
    "dtype": "-",
    "mb": -999.0,
    "mbid": -1,
    "ms": -999.0,
    "msid": -1,
    "ml": -999.0,
    "mlid": -1,
    "algorithm": "-",
    "auth": "analyst",
    "commid": -1,
}

_EVENT_DEFAULTS: dict[str, Any] = {
    "evid": -1,
    "evname": "-",
    "prefor": -1,
    "auth": "analyst",
    "commid": -1,
}

_ASSOC_DEFAULTS: dict[str, Any] = {
    "arid": -1,
    "orid": -1,
    "sta": "-",
    "phase": "P",
    "belief": -1.0,
    "delta": -1.0,
    "seaz": -1.0,
    "esaz": -1.0,
    "timeres": -999.0,
    "timedef": "-",
    "azres": -999.0,
    "azdef": "-",
    "slores": -999.0,
    "slodef": "-",
    "emares": -999.0,
    "wgt": -1.0,
    "vmodel": "-",
    "commid": -1,
}

_ORIGERR_DEFAULTS: dict[str, Any] = {
    "orid": -1,
    "sxx": -1.0, "syy": -1.0, "szz": -1.0, "stt": -1.0,
    "sxy": -1.0, "sxz": -1.0, "syz": -1.0,
    "stx": -1.0, "sty": -1.0, "stz": -1.0,
    "sdobs": -1.0, "smajax": -1.0, "sminax": -1.0, "strike": -1.0,
    "sdepth": -1.0, "stime": -1.0, "conf": 0.9,
    "commid": -1,
}

_WFTAG_DEFAULTS: dict[str, Any] = {
    "tagname": "orid", "tagid": -1, "wfid": -1,
}

_DETECTION_DEFAULTS: dict[str, Any] = {
    "srcid": "-", "tagname": "arid", "sta": "-", "chan": "-",
    "time": -9999999999.999, "arid": -1, "state": "-",
    "filter": "-", "snr": -1.0,
}

_NETMAG_DEFAULTS: dict[str, Any] = {
    "magid": -1, "net": "-", "orid": -1, "evid": -1,
    "magtype": "mb", "nsta": -1, "magnitude": -999.0,
    "uncertainty": -999.0, "auth": "analyst", "commid": -1,
}

_STAMAG_DEFAULTS: dict[str, Any] = {
    "magid": -1, "ampid": -1, "sta": "-", "arid": -1,
    "orid": -1, "evid": -1, "phase": "-", "delta": -1.0,
    "magtype": "mb", "magnitude": -999.0, "uncertainty": -999.0,
    "magres": -999.0, "magdef": "-", "mmodel": "-",
    "auth": "analyst", "commid": -1,
}

_AMPLITUDE_DEFAULTS: dict[str, Any] = {
    "ampid": -1, "arid": -1, "parid": -1, "chan": "-",
    "amp": -1.0, "per": -1.0, "snr": -1.0,
    "amptime": -9999999999.999, "time": -9999999999.999,
    "duration": -1.0, "deltaf": -1.0, "amptype": "-",
    "units": "-", "clip": "n", "inarrival": "n", "auth": "analyst",
}

# ── Colour constants (refreshed from the active theme at dialog open) ─────────

def _refresh_theme_styles():
    """Recompute the module-level colour/style globals from the active theme.

    Called at import time and again at the top of _build_dialog() so every
    dialog open reflects the current theme.
    """
    global _BG_MAIN, _BG_PANEL, _BG_TABLE, _BG_ALT_ROW, _BG_INVALID
    global _FG_TEXT, _FG_DIM, _BORDER
    global _STYLE_DIALOG, _STYLE_BTN, _STYLE_ADD_BTN, _STYLE_DEL_BTN
    global _STYLE_TABLE, _STYLE_TABS

    _BG_MAIN    = theme.get("BG_CANVAS")
    _BG_PANEL   = theme.get("BG_PANEL")
    _BG_TABLE   = theme.get("BG_TABLE")
    _BG_ALT_ROW = theme.get("BG_ALT_ROW")
    _BG_INVALID = theme.get("BG_INVALID")
    _FG_TEXT    = theme.get("FG_TEXT")
    _FG_DIM     = theme.get("FG_DIM")
    _BORDER     = theme.get("BORDER")

    _STYLE_DIALOG = f"background:{_BG_PANEL}; color:{_FG_TEXT};"
    _STYLE_BTN    = (
        "QPushButton {"
        f"  background:{_BG_TABLE}; color:{_FG_TEXT};"
        f"  border: 1px solid {theme.get('BORDER_SUBTLE')};"
        "  padding: 3px 10px;"
        "}"
        "QPushButton:hover {"
        f"  background: {theme.get('BG_HOVER')};"
        "}"
        "QPushButton:pressed {"
        f"  background: {theme.get('BG_PANEL')};"
        "}"
    )
    _STYLE_ADD_BTN = (
        "QPushButton {"
        f"  background: {theme.get('SUCCESS')}; "
        f"color: {theme.fg_for(theme.get('SUCCESS'))};"
        "  border: none;"
        "  padding: 3px 10px;"
        "}"
        f"QPushButton:hover {{ background: {theme.get('SUCCESS_HOVER')}; }}"
    )
    _STYLE_DEL_BTN = (
        "QPushButton {"
        f"  background: {theme.get('DANGER_DARK')}; "
        f"color: {theme.fg_for(theme.get('DANGER_DARK'))};"
        "  border: none;"
        "  padding: 3px 10px;"
        "}"
        f"QPushButton:hover {{ background: {theme.get('DANGER_HOVER')}; }}"
    )
    _STYLE_TABLE = (
        f"QTableWidget {{ background: {_BG_TABLE}; color: {_FG_TEXT};"
        f"  gridline-color: {_BORDER}; border: none; }}"
        f"QHeaderView::section {{ background: {_BG_PANEL}; color: {_FG_DIM};"
        f"  border: 1px solid {_BORDER}; padding: 2px 4px; }}"
        f"QTableWidget::item:selected {{ background: {theme.get('ACCENT')}; "
        f"color: {theme.fg_for(theme.get('ACCENT'))}; }}"
        f"QScrollBar:vertical {{ background: {_BG_TABLE}; width: 10px; }}"
        f"QScrollBar::handle:vertical {{ background: {theme.get('BORDER_SUBTLE')}; border-radius: 5px; }}"
        f"QScrollBar:horizontal {{ background: {_BG_TABLE}; height: 10px; }}"
        f"QScrollBar::handle:horizontal {{ background: {theme.get('BORDER_SUBTLE')}; border-radius: 5px; }}"
    )
    _STYLE_TABS = (
        "QTabWidget::pane {"
        f"  border: 1px solid {_BORDER}; background: {_BG_PANEL};"
        "}"
        "QTabBar::tab {"
        f"  background: {_BG_TABLE}; color: {_FG_DIM};"
        f"  padding: 5px 22px; border: 1px solid {theme.get('BORDER_SUBTLE')};"
        "  margin-right: 2px; min-width: 90px;"
        "}"
        "QTabBar::tab:selected {"
        f"  background: {_BG_PANEL}; color: {_FG_TEXT};"
        f"  border-bottom: 2px solid {theme.get('ACCENT')};"
        "}"
        "QTabBar::tab:hover {"
        f"  background: {theme.get('BG_HOVER')}; color: {_FG_TEXT};"
        "}"
    )


_refresh_theme_styles()


# ── Validation helpers ────────────────────────────────────────────────────────

def _valid_jdate(val: str) -> bool:
    """Return True if val is an integer YYYYDDD > 0."""
    try:
        v = int(val)
        return v > 0 and len(str(abs(v))) == 7
    except (ValueError, TypeError):
        return False


def _valid_offdate(val: str, ondate_val: str | None = None) -> bool:
    """offdate is valid if it is -1 or a YYYYDDD integer > ondate."""
    try:
        v = int(val)
        if v == -1:
            return True
        if not (v > 0 and len(str(abs(v))) == 7):
            return False
        if ondate_val is not None:
            try:
                return v > int(ondate_val)
            except (ValueError, TypeError) as e:
                _dbg(2, f"dialogs.metadata_dialog._valid_offdate swallowed: {e}")
        return True
    except (ValueError, TypeError):
        return False


def _valid_lat(val: str) -> bool:
    try:
        return -90.0 <= float(val) <= 90.0
    except (ValueError, TypeError):
        return False


def _valid_lon(val: str) -> bool:
    try:
        return -180.0 <= float(val) <= 180.0
    except (ValueError, TypeError):
        return False


def _valid_refsta(val: str) -> bool:
    """
    refsta is any non-empty station/array code string.
    We do NOT cross-reference against the local site table because refsta
    commonly points to an array name (e.g. 'I53US') that is not itself a
    downloaded element station.
    """
    return True


def _cast_value(col: str, raw: str) -> Any:
    """
    Best-effort cast of raw string to the correct Python type for *col*.
    Returns the cast value, or raw if no rule matches.
    """
    float_cols = {
        "lat", "lon", "elev", "dnorth", "deast",
        "edepth", "hang", "vang",
        "time", "endtime", "calratio", "calper", "tshift",
        "samprate", "ncalib", "ncalper",
        "deltim", "azimuth", "delaz", "slow", "delslo",
        "ema", "rect", "amp", "per", "logat", "snr",
        "depth", "mb", "ms", "ml", "depdp",
    }
    int_cols = {
        "ondate", "offdate", "inid", "chanid", "jdate",
        "arid", "orid", "evid", "stassid", "commid",
        "nass", "ndef", "ndp", "grn", "srn", "mbid", "msid", "mlid",
        "wfid", "nsamp", "foff",
    }
    if col in float_cols:
        try:
            return float(raw)
        except (ValueError, TypeError):
            return raw
    if col in int_cols:
        try:
            return int(raw)
        except (ValueError, TypeError):
            return raw
    return raw


# ── Epoch-time display helpers ────────────────────────────────────────────────
# CSS3.0 stores time as epoch seconds — the DB keeps that; only the table
# CELLS show/accept human-readable UTC ("YYYY-MM-DD HH:MM:SS.sss").

_EPOCH_NULL = -9999999999.0   # CSS null time


def _fmt_epoch(val) -> str:
    """Epoch seconds → 'YYYY-MM-DD HH:MM:SS.sss' (UTC) for display.
    Nulls/non-numerics pass through unchanged."""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "" if val is None else str(val)
    if f <= _EPOCH_NULL:
        return str(val)
    from obspy import UTCDateTime
    dt = UTCDateTime(round(f, 3))
    return dt.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]


def _parse_epoch(raw: str) -> float:
    """Human time string (or plain epoch number) → epoch seconds.
    Raises ValueError when unparseable."""
    raw = raw.strip()
    try:
        return float(raw)               # plain epoch still accepted
    except ValueError:
        pass
    from obspy import UTCDateTime
    try:
        return float(UTCDateTime(raw.replace(' ', 'T')))
    except Exception:
        raise ValueError(f'unparseable time: {raw!r}')


# ── Per-tab logic class ───────────────────────────────────────────────────────

class _MetaTab(QWidget):
    """
    A single metadata tab: table + Add/Delete/Reload buttons.

    Parameters
    ----------
    tab_name   : human-readable name (Site, Sitechan, …)
    columns    : ordered list of column names to display
    fetch_fn   : callable() → list[dict] — loads all rows from DB
    save_fn    : callable(row_dict) — persists a single edited row to DB
    delete_fn  : callable(row_dict) — deletes a single row from DB
    insert_fn  : callable(row_dict) — inserts a new row into DB
    defaults   : dict of default values for Add Row
    pk_cols    : column names that form the natural key (used for save/delete)
    """

    def __init__(
        self,
        tab_name: str,
        columns: list[str],
        fetch_fn,
        save_fn,
        delete_fn,
        insert_fn,
        defaults: dict[str, Any],
        pk_cols: list[str],
        reload_after_insert: bool = False,
        selection_action: tuple | None = None,
        cascade_confirm: bool = False,
        time_cols: set[str] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._tab_name           = tab_name
        self._columns            = columns
        self._fetch_fn           = fetch_fn
        self._save_fn            = save_fn
        self._delete_fn          = delete_fn
        self._insert_fn          = insert_fn
        self._defaults           = defaults
        self._pk_cols            = pk_cols
        self._selection_action = selection_action
        self._sel_action_btn   = None
        self._cascade_confirm  = cascade_confirm
        # Columns stored as epoch seconds but shown/edited as human UTC time
        self._time_cols        = time_cols or set()

        # Row data cache — list[dict] parallel to table rows
        self._row_data: list[dict] = []
        self._editing    = False   # guard to suppress recursive cellChanged
        self._sort_col   = -1     # last sorted column index (-1 = unsorted)
        self._sort_asc   = True   # current sort direction

        self._build_ui()
        self._load()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        mono = QFont("Arial", 11)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(5)

        # ── Table ─────────────────────────────────────────────────────────────
        self._table = QTableWidget()
        self._table.setFont(mono)
        self._table.setColumnCount(len(self._columns))
        self._table.setHorizontalHeaderLabels(self._columns)
        self._table.setStyleSheet(_STYLE_TABLE)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                    QAbstractItemView.EditTrigger.SelectedClicked)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.verticalHeader().setDefaultSectionSize(22)
        self._table.verticalHeader().setStyleSheet(
            f"background:{_BG_PANEL}; color:{_FG_DIM}; border:none;"
        )
        # Alt-row colours via palette override
        from PySide6.QtGui import QPalette
        pal = self._table.palette()
        pal.setColor(QPalette.ColorRole.Base,        QColor(_BG_TABLE))
        pal.setColor(QPalette.ColorRole.AlternateBase, QColor(_BG_ALT_ROW))
        pal.setColor(QPalette.ColorRole.Text,         QColor(_FG_TEXT))
        self._table.setPalette(pal)
        self._table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        layout.addWidget(self._table)

        # ── Button row ────────────────────────────────────────────────────────
        btn_row = QWidget()
        btn_row.setStyleSheet(f"background:{_BG_PANEL};")
        bl = QHBoxLayout(btn_row)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)

        self._status_lbl = QLabel("")
        self._status_lbl.setFont(QFont("Arial", 10))
        self._status_lbl.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
        bl.addWidget(self._status_lbl)
        bl.addStretch()

        # Optional selection-dependent action button (e.g. Set as Preferred)
        if self._selection_action is not None:
            sa_label, sa_style, sa_fn = self._selection_action
            self._sel_action_btn = QPushButton(sa_label)
            self._sel_action_btn.setFont(QFont("Arial", 11))
            self._sel_action_btn.setStyleSheet(sa_style)
            self._sel_action_btn.setEnabled(False)
            def _on_sel_action(_checked=False, _fn=sa_fn):
                rows = self._table.selectionModel().selectedRows()
                if not rows:
                    return
                row_idx = rows[0].row()
                if row_idx < len(self._row_data):
                    _fn(self._row_data[row_idx])
            self._sel_action_btn.clicked.connect(_on_sel_action)
            bl.addWidget(self._sel_action_btn)

        for label, style, slot in [
            ("Add Row",    _STYLE_ADD_BTN, self._add_row),
            ("Delete Row", _STYLE_DEL_BTN, self._delete_row),
            ("Reload",     _STYLE_BTN,     self._reload_all),
        ]:
            btn = QPushButton(label)
            btn.setFont(QFont("Arial", 11))
            btn.setStyleSheet(style)
            btn.clicked.connect(slot)
            if label == "Add Row":
                btn.setToolTip(
                    "Append a blank editable row; it is written to the\n"
                    "database when you finish editing its cells.")
            elif label == "Reload":
                btn.setToolTip("Discard unsaved edits and re-read this table from the database.")
            if label == "Delete Row" and self._delete_fn is None:
                btn.setEnabled(False)
                btn.setToolTip("Rows cannot be deleted from this table.")
            elif label == "Delete Row":
                btn.setToolTip("Delete the selected row from the database.")
            bl.addWidget(btn)

        # Enable/disable selection button based on row selection
        if self._sel_action_btn is not None:
            _btn_ref = self._sel_action_btn
            def _on_selection_changed(*_):
                _btn_ref.setEnabled(
                    len(self._table.selectionModel().selectedRows()) > 0)
            self._table.selectionModel().selectionChanged.connect(
                _on_selection_changed)

        layout.addWidget(btn_row)

        # Connect cell-changed signal
        self._table.cellChanged.connect(self._on_cell_changed)

        # Double-click column header → sort; second double-click → reverse
        self._table.horizontalHeader().sectionDoubleClicked.connect(self._sort_by_col)

    # ── Data loading ──────────────────────────────────────────────────────────

    def _load(self):
        """Re-fetch all rows from DB and repopulate the table."""
        self._editing = True   # suspend signal handling during bulk fill
        try:
            db = _st._db[0]
            if db is None:
                self._row_data = []
                self._table.setRowCount(0)
                self._set_status("No database open.", error=True)
                return
            self._row_data = self._fetch_fn()
            self._table.setRowCount(len(self._row_data))
            for r_idx, row in enumerate(self._row_data):
                for c_idx, col in enumerate(self._columns):
                    val = row.get(col, "")
                    if col in self._time_cols:
                        text = _fmt_epoch(val)
                    else:
                        text = "" if val is None else str(val)
                    item = _NumSortItem(text)
                    item.setForeground(QBrush(QColor(_FG_TEXT)))
                    if c_idx == 0:
                        item.setData(Qt.ItemDataRole.UserRole, r_idx)
                    self._table.setItem(r_idx, c_idx, item)
            self._sort_col = -1   # reset sort state on reload
            self._set_status(f"{len(self._row_data)} row(s) loaded.")
        except Exception as exc:
            self._set_status(f"Load error: {exc}", error=True)
        finally:
            self._editing = False

    # ── Cell editing ──────────────────────────────────────────────────────────

    def _on_cell_changed(self, row: int, col: int):
        if self._editing:
            return
        if row >= len(self._row_data):
            return

        item = self._table.item(row, col)
        if item is None:
            return
        raw = item.text().strip()
        col_name = self._columns[col]

        # ── Validate ──────────────────────────────────────────────────────────
        ok = self._validate_cell(row, col, col_name, raw)
        if not ok:
            item.setBackground(QBrush(QColor(_BG_INVALID)))
            self._set_status(
                f"Invalid value for '{col_name}': {raw!r}", error=True
            )
            set_status(f"[Metadata] Invalid '{col_name}': {raw!r}")
            return
        else:
            item.setBackground(QBrush(QColor(_BG_TABLE)))

        # ── Update in-memory cache ────────────────────────────────────────────
        if col_name in self._time_cols:
            cast_val = _parse_epoch(raw)     # human time → epoch (DB stays CSS)
            self._editing = True
            try:
                item.setText(_fmt_epoch(cast_val))   # normalize the display
            finally:
                self._editing = False
        else:
            cast_val = _cast_value(col_name, raw)
        # If a primary-key column itself is edited, the DB row must be looked
        # up by its ORIGINAL key — capture it before mutating the cache.
        orig_pk = None
        if col_name in self._pk_cols and self._row_data[row].get(col_name) != cast_val:
            orig_pk = {k: self._row_data[row].get(k) for k in self._pk_cols}
        self._row_data[row][col_name] = cast_val

        # ── Persist to DB ─────────────────────────────────────────────────────
        try:
            if orig_pk is not None:
                self._save_fn(self._row_data[row], orig_pk=orig_pk)
            else:
                self._save_fn(self._row_data[row])
            self._set_status(f"Saved {self._tab_name} row {row + 1}.")
            set_status(f"[Metadata] {self._tab_name} row {row + 1} updated.")
        except Exception as exc:
            self._set_status(f"Save error: {exc}", error=True)
            set_status(f"[Metadata] Save error: {exc}")

    def _validate_cell(self, row: int, col: int, col_name: str, raw: str) -> bool:
        """Return True if the value is acceptable."""
        # Required fields cannot be blank
        if col_name in ("sta", "chan", "ondate") and raw == "":
            return False

        if col_name in self._time_cols:
            try:
                _parse_epoch(raw)
                return True
            except ValueError:
                return False

        if col_name == "lat":
            return _valid_lat(raw)
        if col_name == "lon":
            return _valid_lon(raw)
        if col_name == "ondate":
            return _valid_jdate(raw)
        if col_name == "offdate":
            ondate_item = self._table.item(
                row, self._columns.index("ondate")
            ) if "ondate" in self._columns else None
            ondate_val = ondate_item.text().strip() if ondate_item else None
            return _valid_offdate(raw, ondate_val)
        if col_name == "refsta":
            return _valid_refsta(raw)
        return True

    # ── Add row ───────────────────────────────────────────────────────────────

    def _add_row(self):
        db = _st._db[0]
        if db is None:
            self._set_status("No database open.", error=True)
            return

        # Refresh defaults that depend on current time
        new_defaults = dict(self._defaults)
        if "ondate" in new_defaults:
            new_defaults["ondate"] = _today_jdate()
        if "jdate" in new_defaults:
            new_defaults["jdate"] = _today_jdate()

        try:
            self._insert_fn(new_defaults)
        except Exception as exc:
            self._set_status(f"Insert error: {exc}", error=True)
            set_status(f"[Metadata] Insert error: {exc}")
            return

        if self._reload_after_insert:
            # Re-fetch from DB so auto-assigned IDs (arid, orid, chanid) are correct
            self._load()
            self._set_status(f"New {self._tab_name} row added.")
            set_status(f"[Metadata] New {self._tab_name} row added.")
            return

        self._row_data.append(dict(new_defaults))
        r_idx = len(self._row_data) - 1

        self._editing = True
        try:
            self._table.setRowCount(r_idx + 1)
            for c_idx, col in enumerate(self._columns):
                val = new_defaults.get(col, "")
                if col in self._time_cols:
                    text = _fmt_epoch(val)
                else:
                    text = "" if val is None else str(val)
                item = _NumSortItem(text)
                item.setForeground(QBrush(QColor(_FG_TEXT)))
                if c_idx == 0:
                    item.setData(Qt.ItemDataRole.UserRole, r_idx)
                self._table.setItem(r_idx, c_idx, item)
        finally:
            self._editing = False

        self._table.scrollToItem(self._table.item(r_idx, 0))
        self._set_status(f"New {self._tab_name} row added.")
        set_status(f"[Metadata] New {self._tab_name} row added.")

    # ── Delete row ────────────────────────────────────────────────────────────

    def _delete_row(self):
        if self._delete_fn is None:
            self._set_status("Rows cannot be deleted from this table.", error=True)
            return

        selected = sorted(
            {idx.row() for idx in self._table.selectedIndexes()},
            reverse=True,
        )
        selected = [r for r in selected if 0 <= r < len(self._row_data)]
        if not selected:
            self._set_status("Select row(s) to delete.", error=True)
            return

        db = _st._db[0]
        if db is None:
            self._set_status("No database open.", error=True)
            return

        n = len(selected)

        if self._cascade_confirm:
            # Cascade tabs: delete_fn handles its own confirmation dialog
            # and emits signals that trigger _load() on all tabs.
            # Per-row dialogs until "Yes to All" — then the remaining rows
            # are combined into ONE cascade / transaction (bulk delete).
            row_dicts = [self._row_data[r] for r in selected
                         if r < len(self._row_data)]
            deleted = 0
            _yes_all = False
            i = 0
            while i < len(row_dicts):
                if _yes_all:
                    remaining = row_dicts[i:]
                    try:
                        confirmed, _ = self._delete_fn(
                            remaining, yes_to_all=True)
                    except Exception as exc:
                        self._set_status(f"Cascade error: {exc}", error=True)
                        set_status(f"[Metadata] Cascade error: {exc}")
                        break
                    if confirmed:
                        deleted += len(remaining)
                    break
                try:
                    confirmed, _yes_all = self._delete_fn(
                        row_dicts[i], yes_to_all=False)
                except Exception as exc:
                    self._set_status(f"Cascade error: {exc}", error=True)
                    set_status(f"[Metadata] Cascade error: {exc}")
                    i += 1
                    continue
                if confirmed:
                    deleted += 1
                elif not _yes_all:
                    break   # Cancel stops the whole batch
                i += 1
            if deleted:
                # Signals already triggered _load() on all tabs via
                # _on_wfdisc_changed; just update status.
                self._set_status(
                    f"{deleted} {self._tab_name} "
                    f"row{'s' if deleted != 1 else ''} deleted (cascade).")
                set_status(
                    f"[Metadata] {deleted} {self._tab_name} "
                    f"row{'s' if deleted != 1 else ''} deleted.")
            return

        # ── Standard (non-cascade) confirmation and deletion ──────────────────
        reply = QMessageBox.question(
            self,
            f"Delete {self._tab_name} Row{'s' if n > 1 else ''}",
            f"Delete {n} {self._tab_name} row{'s' if n > 1 else ''}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        errors = []
        deleted = 0
        for row in selected:
            if row >= len(self._row_data):
                continue
            row_dict = self._row_data[row]
            try:
                self._delete_fn(row_dict)
            except Exception as exc:
                errors.append(str(exc))
                continue
            self._editing = True
            try:
                self._table.removeRow(row)
                if row < len(self._row_data):
                    self._row_data.pop(row)
            finally:
                self._editing = False
            deleted += 1

        if errors:
            self._set_status(
                f"Deleted {deleted}, {len(errors)} error(s): {errors[0]}",
                error=True)
            set_status(f"[Metadata] Delete errors: {errors[0]}")
        else:
            self._set_status(
                f"{deleted} {self._tab_name} "
                f"row{'s' if deleted != 1 else ''} deleted.")
            set_status(
                f"[Metadata] {deleted} {self._tab_name} "
                f"row{'s' if deleted != 1 else ''} deleted.")

    # ── Status helper ─────────────────────────────────────────────────────────

    def _sort_by_col(self, col: int):
        """Sort table by *col*; double-click same column reverses direction."""
        from PySide6.QtCore import Qt as _Qt
        if col == self._sort_col:
            self._sort_asc = not self._sort_asc
        else:
            self._sort_asc = True
            self._sort_col = col

        order = _Qt.AscendingOrder if self._sort_asc else _Qt.DescendingOrder

        self._editing = True
        try:
            self._table.sortByColumn(col, order)
            # Rebuild _row_data to match the new visual row order.
            # Each row's column-0 item carries the original row index in UserRole.
            orig_data = list(self._row_data)
            new_row_data = []
            for visual_row in range(self._table.rowCount()):
                item0 = self._table.item(visual_row, 0)
                orig_idx = item0.data(_Qt.ItemDataRole.UserRole) if item0 is not None else visual_row
                if orig_idx is not None and orig_idx < len(orig_data):
                    new_row_data.append(orig_data[orig_idx])
                else:
                    new_row_data.append({})
            self._row_data = new_row_data
            # Stamp updated positions back into UserRole so further sorts are correct.
            for visual_row in range(self._table.rowCount()):
                item0 = self._table.item(visual_row, 0)
                if item0 is not None:
                    item0.setData(_Qt.ItemDataRole.UserRole, visual_row)
        finally:
            self._editing = False

    def _reload_all(self):
        """Reload all tabs in the same parent group from DB."""
        from PySide6.QtWidgets import QTabWidget
        parent = self.parent()
        while parent is not None and not isinstance(parent, QTabWidget):
            parent = parent.parent()
        if parent is not None:
            for i in range(parent.count()):
                tab = parent.widget(i)
                if hasattr(tab, '_load'):
                    try:
                        tab._load()
                    except Exception:
                        pass
            self._set_status("Group reloaded from DB.")
            set_status("[Metadata] Table group reloaded.")
        else:
            self._load()

    def _set_status(self, msg: str, *, error: bool = False):
        colour = theme.get('FG_ERROR') if error else _FG_DIM
        self._status_lbl.setStyleSheet(
            f"color:{colour}; background:{_BG_PANEL};"
        )
        self._status_lbl.setText(msg)


# ── Shared viewer-removal helper ─────────────────────────────────────────────

def _remove_sta_chan_from_viewer(sta: str, chan: str,
                                 t0: float = None, t1: float = None):
    """Remove (sta, chan) from unique_traces, clear its cache entry, and redraw.
    Called by every delete adapter that touches station identity data.
    When t0/t1 are given, only traces whose starttime falls inside the
    epoch window are removed (epoch-scoped deletes)."""
    def _hit(tr):
        if tr.stats.station != sta or tr.stats.channel != chan:
            return False
        if t0 is None and t1 is None:
            return True
        ts = float(tr.stats.starttime)
        return ((t0 is None or ts >= t0) and (t1 is None or ts <= t1))

    unique = _st.state.get("unique_traces", [])
    removed_sids = {
        getattr(tr, '_slot_id', None) for tr in unique if _hit(tr)
    }
    _st.state["unique_traces"] = [tr for tr in unique if not _hit(tr)]
    # Hidden traces go too — project save would otherwise write them back
    _st.state["hidden_traces"] = [tr for tr in _st.state.get("hidden_traces") or []
                                  if not _hit(tr)]
    cache = _st.state.get("cache") or {}
    _st.state["cache"] = {k: v for k, v in cache.items() if k[0] not in removed_sids}
    # Only drop resp removal for the station if no channels of it remain loaded
    rs = _st.state.get("resp_stas")
    if rs and not any(tr.stats.station == sta for tr in _st.state["unique_traces"]):
        rs.discard(sta)
    try:
        from ..plot.canvas import redraw
        redraw()
    except Exception as e:
        _dbg(2, f"dialogs.metadata_dialog._remove_sta_chan_from_viewer swallowed: {e}")
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.wfdisc_changed.emit()


# ── DB save/delete/insert adapters ────────────────────────────────────────────

def _save_site(row: dict, orig_pk: dict | None = None):
    db = _st._db[0]
    if db is None:
        return
    key = orig_pk or row          # look up by ORIGINAL key when a PK col was edited
    update_fields = {k: v for k, v in row.items()
                     if k not in ("sta", "ondate") or (orig_pk and key.get(k) != v)}
    if not db.update_site(key["sta"], int(key["ondate"]), update_fields):
        raise ValueError(f"site row ({key['sta']}, {key['ondate']}) not found")



def _insert_site(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.import_site([row])


def _save_sitechan(row: dict, orig_pk: dict | None = None):
    db = _st._db[0]
    if db is None:
        return
    key = orig_pk or row
    update_fields = {
        k: v for k, v in row.items()
        if k not in ("sta", "chan", "ondate") or (orig_pk and key.get(k) != v)
    }
    if not db.update_sitechan(key["sta"], key["chan"], int(key["ondate"]),
                              update_fields):
        raise ValueError(
            f"sitechan row ({key['sta']}, {key['chan']}, {key['ondate']}) not found")
    db.fill_chanids()      # epoch / chan edit: re-link wfdisc/arrival/sensor


# ── Epoch-scoped metadata delete helpers ──────────────────────────────────────

_CSS_T_HI = 9999999999.999


def _loaded_epochs() -> list:
    """(sta, chan, starttime) for every loaded trace — the 'still in use'
    guard for epoch cascades."""
    return [(tr.stats.station, tr.stats.channel, float(tr.stats.starttime))
            for tr in _st.state.get("unique_traces") or []]


def _sitechan_epoch(row: dict) -> tuple:
    """Convert a sitechan row's ondate/offdate to an epoch window."""
    from ..analysis.db import _jdate_to_epoch
    ondate  = int(row.get('ondate') or -1)
    offdate = int(row.get('offdate') or -1)
    t0 = _jdate_to_epoch(ondate) if ondate > 0 else -_CSS_T_HI
    # offdate+86400 is exactly the next epoch's ondate midnight — stop a
    # hair before so the window can't clip the neighbouring epoch's rows.
    t1 = (_jdate_to_epoch(offdate) + 86399.999) if offdate > 0 else _CSS_T_HI
    return t0, t1


def _confirm_epoch_delete(desc: str) -> str | None:
    """Two-mode scope dialog for metadata deletes.
    Returns 'meta', 'data', or None (cancel)."""
    from PySide6.QtWidgets import QMessageBox
    m = QMessageBox()
    m.setIcon(QMessageBox.Icon.Question)
    m.setWindowTitle("Delete Scope")
    m.setStyleSheet(
        f"background:{_BG_PANEL}; color:{theme.get('FG_TEXT')};")
    m.setText(
        f"{desc}\n\n"
        "Metadata only — delete the metadata rows for this epoch.  "
        "Waveforms, arrivals, and loaded traces are kept; sitechan/site "
        "are swept only when nothing references them anymore.\n\n"
        "Channel + data — also delete the wfdisc rows, arrivals, and "
        "loaded traces inside this epoch.\n\n"
        "Other epochs of the same channel are never touched.")
    b_meta = m.addButton("Metadata only",
                         QMessageBox.ButtonRole.AcceptRole)
    b_data = m.addButton("Channel + data",
                         QMessageBox.ButtonRole.DestructiveRole)
    m.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    m.setDefaultButton(b_meta)
    m.exec()
    cb = m.clickedButton()
    if cb is b_meta:
        return 'meta'
    if cb is b_data:
        return 'data'
    return None


def _emit_arrivals_and_wfdisc():
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.wfdisc_changed.emit()
        _s.arrivals_changed.emit()


def _delete_sitechan(row, yes_to_all: bool = False):
    db = _st._db[0]
    if db is None:
        return (False, False)
    rows = row if isinstance(row, list) else [row]
    _desc = ", ".join(f"{r.get('sta','?')}.{r.get('chan','?')} "
                      f"ondate={r.get('ondate','?')}" for r in rows[:6])
    mode = _confirm_epoch_delete(f"Delete sitechan row(s): {_desc}")
    if mode is None:
        return (False, False)
    for r in rows:
        sta  = str(r.get("sta", "")).strip()
        chan = str(r.get("chan", "")).strip()
        t0, t1 = _sitechan_epoch(r)
        db.cascade_delete_channel_epoch(
            sta, chan, t0, t1,
            delete_sitechan_rows=True,          # explicit target
            delete_data=(mode == 'data'),
            loaded_epochs=_loaded_epochs())
        if mode == 'data':
            _remove_sta_chan_from_viewer(sta, chan, t0, t1)
    db.fill_chanids()      # rows that pointed at the deleted epoch(s)
    _emit_arrivals_and_wfdisc()
    return (True, False)


def _insert_sitechan(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.import_sitechan([row])
    db.fill_chanids()


def _save_sensor(row: dict, orig_pk: dict | None = None):
    db = _st._db[0]
    if db is None:
        return
    key = orig_pk or row
    update_fields = {
        k: v for k, v in row.items()
        if k not in ("sta", "chan", "time") or (orig_pk and key.get(k) != v)
    }
    if not db.update_sensor(key["sta"], key["chan"], float(key["time"]),
                            update_fields):
        raise ValueError(
            f"sensor row ({key['sta']}, {key['chan']}, {key['time']}) not found")


def _delete_sensor(row, yes_to_all: bool = False):
    db = _st._db[0]
    if db is None:
        return (False, False)
    rows = row if isinstance(row, list) else [row]
    _desc = ", ".join(f"{r.get('sta','?')}.{r.get('chan','?')}"
                      for r in rows[:6])
    mode = _confirm_epoch_delete(f"Delete sensor epoch(s): {_desc}")
    if mode is None:
        return (False, False)
    for r in rows:
        sta  = str(r.get("sta", "")).strip()
        chan = str(r.get("chan", "")).strip()
        t0   = float(r.get("time", -_CSS_T_HI))
        t1   = float(r.get("endtime", _CSS_T_HI))
        db.cascade_delete_channel_epoch(
            sta, chan, t0, t1,
            delete_sitechan_rows='auto',
            delete_data=(mode == 'data'),
            loaded_epochs=_loaded_epochs())
        if sta and chan:
            # Tombstone prevents populate_instrument_sensor_from_inventory
            # re-inserting on the next inventory merge / project save.
            _st.state.setdefault("_sensor_tombstones", set()).add(
                (sta, chan, t0))
        if mode == 'data':
            _remove_sta_chan_from_viewer(sta, chan, t0, t1)
    _emit_arrivals_and_wfdisc()
    return (True, False)


def _insert_sensor(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.import_sensor([row])


def _save_instrument(row: dict):
    db = _st._db[0]
    if db is None:
        return
    update_fields = {k: v for k, v in row.items() if k != "inid"}
    db.update_instrument(int(row["inid"]), update_fields)


def _delete_instrument(row, yes_to_all: bool = False):
    db = _st._db[0]
    if db is None:
        return (False, False)
    rows = row if isinstance(row, list) else [row]
    inids = [int(r["inid"]) for r in rows if r.get("inid") is not None]
    if not inids:
        return (False, False)

    # Instrument has no sta/chan — look up the sensor epochs referencing
    # each inid so the cascade stays epoch-scoped.
    sens_by_inid = {i: db.get_sensor_rows_by_inid(i) for i in inids}
    n_eps = sum(len(v) for v in sens_by_inid.values())
    _desc = (f"Delete instrument row(s) inid={inids[:6]} "
             f"({n_eps} sensor epoch(s) reference them)")
    if n_eps:
        mode = _confirm_epoch_delete(_desc)
        if mode is None:
            return (False, False)
    else:
        mode = 'meta'   # already orphaned — nothing to cascade

    for inid in inids:
        for sr in sens_by_inid.get(inid, []):
            sta  = str(sr.get("sta", "")).strip()
            chan = str(sr.get("chan", "")).strip()
            t0   = float(sr.get("time", -_CSS_T_HI))
            t1   = float(sr.get("endtime", _CSS_T_HI))
            db.cascade_delete_channel_epoch(
                sta, chan, t0, t1,
                delete_sitechan_rows='auto',
                delete_data=(mode == 'data'),
                loaded_epochs=_loaded_epochs(),
                inid=inid)
            if sta and chan:
                _st.state.setdefault("_sensor_tombstones", set()).add(
                    (sta, chan, t0))
            if mode == 'data':
                _remove_sta_chan_from_viewer(sta, chan, t0, t1)
        # The orphan sweep inside the cascade normally takes the instrument;
        # delete directly for the already-orphaned case (idempotent).
        db.delete_instrument(inid)
    _emit_arrivals_and_wfdisc()
    return (True, False)


def _insert_instrument(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.import_instrument([row])


# ── Wfdisc adapters ───────────────────────────────────────────────────────────

def _save_wfdisc(row: dict):
    db = _st._db[0]
    if db is None:
        return
    wfid = row.get('wfid')
    if not wfid or int(wfid) <= 0:
        return
    update_fields = {k: v for k, v in row.items() if k != 'wfid'}
    db.update_wfdisc(int(wfid), update_fields)


def _insert_wfdisc(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.register_waveform(
        sta=row.get('sta', 'NEW'),
        chan=row.get('chan', '-'),
        t0=float(row.get('time', 0)),
        t1=float(row.get('endtime', 0)),
        nsamp=int(row.get('nsamp', 0)),
        samprate=float(row.get('samprate', 1.0)),
        filepath=str(row.get('dfile', '-')),
        calib=float(row.get('calib', 1.0)),
        datatype=str(row.get('datatype', 'sac')),
    )


# ── Arrival adapters ──────────────────────────────────────────────────────────

def _save_arrival(row: dict):
    db = _st._db[0]
    if db is None:
        return
    arid = row.get('arid')
    if not arid or int(arid) <= 0:
        return
    update_fields = {k: v for k, v in row.items() if k not in ('arid',)}
    db.update_arrival(int(arid), update_fields)
    # Refresh canvas pick labels so phase-name changes appear immediately
    try:
        from ..picks import load_db_picks
        load_db_picks()
    except Exception as e:
        _dbg(2, f"dialogs.metadata_dialog._save_arrival swallowed: {e}")


def _delete_arrival(row: dict):
    db = _st._db[0]
    if db is None:
        return
    arid = row.get('arid')
    if arid is not None:
        db.delete_arrival(int(arid))
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.arrivals_changed.emit()


def _insert_arrival(row: dict):
    db = _st._db[0]
    if db is None:
        return
    r = dict(row)
    r['arid'] = None   # force auto-assignment
    if not db.import_arrivals([r]):
        raise ValueError("an identical arrival (sta, chan, time, phase) "
                         "already exists — nothing inserted; edit that row")


# ── Origin adapters ───────────────────────────────────────────────────────────

def _save_origin(row: dict):
    db = _st._db[0]
    if db is None:
        return
    orid = row.get('orid')
    if not orid or int(orid) <= 0:
        return
    update_fields = {k: v for k, v in row.items() if k not in ('orid',)}
    db.update_origin(int(orid), **update_fields)
    # Sync runtime state so canvas/map/TauP see the updated origin immediately
    _sync_origin_from_row(row)
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.origin_changed.emit()


def _activate_fallback_origin():
    """The active origin was deleted — activate a surviving origin (an
    event's prefor when one survives, else the lowest orid) so pick
    association colors stay engaged.  Clears the event when no origins
    remain."""
    from ..actions import set_event
    db = _st._db[0]
    remaining = []
    if db is not None:
        try:
            remaining = db.get_origins()
        except Exception as e:
            print(f"  fallback origin lookup: {e}")
    if not remaining:
        set_event(None, None, None, "", 0.0, orid=None)
        return
    pick = None
    try:
        prefors = db.get_prefor_orids()
        pick = next((o for o in
                     sorted(remaining, key=lambda o: int(o['orid']))
                     if int(o['orid']) in prefors), None)
    except Exception as e:
        print(f"  fallback origin prefor: {e}")
    if pick is None:
        pick = min(remaining, key=lambda o: int(o['orid']))
    set_event(lat=pick.get('lat'), lon=pick.get('lon'),
              time=pick.get('time'), depth=pick.get('depth'),
              orid=int(pick['orid']))
    print(f"  active origin deleted — fell back to ORID:{pick['orid']}")


def _cascade_delete_by_orid(orid, notify=True):
    """Delete assoc, arrivals, origerr, netmag/stamag, origin, and event
    rows for a given orid.  notify=False suppresses the arrivals_changed emit so bulk
    callers (bulletin import removing many orphan origins) can emit it
    once at the end instead of triggering a full table re-read per orid."""
    db = _st._db[0]
    if db is None or orid is None:
        return
    orid = int(orid)
    # Collect arids associated to this origin, then remove this origin's
    # assoc rows FIRST so shared arrivals (associated to other origins)
    # are preserved along with their other-origin assoc rows.
    my_arids = []
    try:
        my_arids = [int(a['arid']) for a in db.get_associated_picks(orid)
                    if a.get('arid') is not None]
    except Exception as e:
        print(f"  cascade collect arids: {e}")
    try:
        db.delete_associations(orid)
    except Exception as e:
        print(f"  cascade delete assoc: {e}")
    # Delete only arrivals that are now orphaned (no assoc to any other
    # origin) — batched (one statement per table per chunk, one commit)
    # instead of a delete_pick() round trip per arid.
    try:
        if my_arids:
            n_orph = db.delete_unassociated_arrivals(my_arids)
            if n_orph:
                print(f"  [DB] arrival DELETE {n_orph} row(s) "
                      f"orphaned by orid={orid}")
    except Exception as e:
        print(f"  cascade delete arrivals: {e}")
    try:
        db.delete_origerr(orid)
    except Exception as e:
        print(f"  cascade delete origerr: {e}")
    # Netmag/stamag belong to the origin — stale rows left behind get
    # silently adopted when a later session reuses the orid.
    try:
        db.delete_magnitudes_for_orid(orid)
    except Exception as e:
        print(f"  cascade delete netmag/stamag: {e}")
    try:
        db.delete_origin(orid)
    except Exception as e:
        print(f"  cascade delete origin: {e}")
    # Active origin deleted → fall back to a surviving origin
    if _st.state.get("orid") == orid:
        _activate_fallback_origin()
    # Arrivals/assocs may have been removed — sync canvas markers
    if notify:
        from ..signals import _sigs_ref
        _s = _sigs_ref()
        if _s:
            _s.arrivals_changed.emit()


def _delete_origerr(row: dict):
    """Delete origerr → cascades to origin, event, assoc."""
    orid = row.get('orid')
    _cascade_delete_by_orid(orid)
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.origin_changed.emit()


def _delete_assoc(row: dict):
    """Delete a single assoc row. Does NOT cascade."""
    db = _st._db[0]
    if db is None:
        return
    arid = row.get('arid')
    orid = row.get('orid')
    if arid is None or orid is None:
        return
    try:
        db.unassociate(int(arid), int(orid))
    except Exception as e:
        print(f"  delete assoc: {e}")


def _delete_wftag(row: dict):
    """Delete a single wftag provenance link. No cascade — pure link row."""
    db = _st._db[0]
    if db is None:
        return
    db.delete_wftag(str(row.get('tagname', 'orid')),
                    int(row.get('tagid', -1)), int(row.get('wfid', -1)))
    from .. import picks as _pk
    _pk.invalidate_assoc_map()   # wftag map is cached alongside it


def _insert_wftag(row: dict):
    db = _st._db[0]
    if db is None:
        return
    db.add_wftags(str(row.get('tagname', 'orid')),
                  [(int(row.get('tagid', -1)), int(row.get('wfid', -1)))])
    from .. import picks as _pk
    _pk.invalidate_assoc_map()


def _delete_origin(row: dict):
    db = _st._db[0]
    if db is None:
        return
    orid = row.get('orid')
    _cascade_delete_by_orid(orid)
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.origin_changed.emit()


def _sync_origin_from_row(row: dict):
    """Push origin table values into runtime state."""
    try:
        lat = row.get('lat')
        lon = row.get('lon')
        t   = row.get('time')
        from ..actions import set_event_quiet
        if lat is not None:
            set_event_quiet(lat=float(lat))
        if lon is not None:
            set_event_quiet(lon=float(lon))
        dep = row.get('depth')
        if dep is not None and dep != -999.0:
            set_event_quiet(depth=float(dep))
        if t is not None:
            set_event_quiet(time=float(t))
    except Exception as e:
        _dbg(2, f"dialogs.metadata_dialog._sync_origin_from_row swallowed: {e}")


def _insert_origin(row: dict):
    db = _st._db[0]
    if db is None:
        return
    r = dict(row)
    r['orid'] = None
    r['evid'] = None
    if not db.import_origins([r]):
        raise ValueError("an identical origin (time, lat, lon, depth, auth) "
                         "already exists — nothing inserted; edit that row")

# ── Data & Analysis cascade delete ────────────────────────────────────────────

def _get_cascade_state() -> dict | None:
    """Fetch all tables needed for cascade preview."""
    db = _st._db[0]
    if db is None:
        return None
    return {
        'arrivals': db.get_all_arrivals(),
        'assoc':    db.get_all_assoc(),
        'origins':  db.get_origins(),
        'origerrs': db.get_all_origerr(),
        'events':   db.get_all_events(),
        'amplitudes': db.get_all_amplitude(),
        'netmags':  db.get_all_netmag(),
        'stamags':  db.get_all_stamag(),
    }


def _cascade_event_for_orid(orid: int, c: dict, dbs: dict):
    """
    Determine what happens to the event row when orid is deleted.
    Mutates c in place.
    """
    orig = next((o for o in dbs['origins'] if o['orid'] == orid), None)
    if orig is None:
        return
    evid = orig.get('evid')
    if evid is None:
        return
    evt = next((e for e in dbs['events'] if e.get('evid') == evid), None)
    if evt is None:
        return

    # Surviving origins for this evid (exclude all orids already marked for delete)
    orids_going = c['orids'] | {orid}
    surviving = [
        o for o in dbs['origins']
        if o.get('evid') == evid and o['orid'] not in orids_going
    ]

    if not surviving:
        c['evids_delete'].add(evid)
        c['event_info'].append((evid, 'delete', None))
    elif evt.get('prefor') == orid:
        new_prefor = max(o['orid'] for o in surviving)
        c['prefor_updates'][evid] = (evt.get('prefor'), new_prefor)
        c['event_info'].append((evid, 'update_prefor', (orid, new_prefor)))


def _build_cascade(trigger: str, rows: list[dict], dbs: dict) -> dict:
    """
    Dry-run cascade from one or more deletion trigger rows.
    Returns a single combined preview dict so multi-row deletes are
    confirmed and executed in one shot.
    trigger: 'wfdisc' | 'arrival' | 'assoc' | 'origin' | 'origerr'
    """
    c = {
        'trigger':        trigger,
        'trigger_rows':   rows,
        'wfids':          set(),
        'arids':          set(),
        'ampids':         set(),
        'assoc_pairs':    set(),      # (arid, orid)
        'orids':          set(),
        'magids':         set(),      # netmag rows going (orid cascade)
        'stamag_keys':    set(),      # (magid, sta, arid) stamag rows going
        'evids_delete':   set(),
        'prefor_updates': {},         # evid → (old_prefor, new_prefor)
        # Display info
        'arrival_info':   [],         # [(arid, sta, phase)]
        'origin_info':    [],         # [(orid, lat, lon)]
        'event_info':     [],         # [(evid, action, detail)]
    }

    # ── Determine initial arids ────────────────────────────────────────────────
    for row in rows:
        if trigger == 'wfdisc':
            wfid = row.get('wfid')
            if wfid is not None:
                c['wfids'].add(wfid)
            sta = str(row.get('sta', '')).strip()
            chan = str(row.get('chan', '')).strip()
            t0   = float(row.get('time',    0))
            t1   = float(row.get('endtime', 9e9))
            for a in dbs['arrivals']:
                if (a['arid'] not in c['arids'] and
                    str(a.get('sta',  '')).strip() == sta and
                    str(a.get('chan', '')).strip() == chan and
                    t0 <= float(a.get('time', 0)) <= t1):
                    c['arids'].add(a['arid'])
                    c['arrival_info'].append(
                        (a['arid'], a.get('sta', '?'), a.get('iphase', '?')))

        elif trigger == 'arrival':
            if row['arid'] not in c['arids']:
                c['arids'].add(row['arid'])
                c['arrival_info'].append(
                    (row['arid'], row.get('sta', '?'), row.get('iphase', '?')))

        elif trigger == 'assoc':
            c['assoc_pairs'].add((row['arid'], row['orid']))

        elif trigger in ('origin', 'origerr'):
            orid = int(row['orid'])
            if orid in c['orids']:
                continue
            c['orids'].add(orid)
            orig = next((o for o in dbs['origins'] if o['orid'] == orid), None)
            if orig:
                c['origin_info'].append((orid, orig.get('lat'), orig.get('lon')))
            for x in dbs['assoc']:
                if x['orid'] == orid:
                    c['assoc_pairs'].add((x['arid'], x['orid']))
            _cascade_event_for_orid(orid, c, dbs)

        elif trigger == 'event':
            evid = row.get('evid')
            if evid is None or evid in c['evids_delete']:
                continue
            evid = int(evid)
            c['evids_delete'].add(evid)
            c['event_info'].append((evid, 'delete', None))
            # Event delete takes ALL its origins (not just prefor)
            for o in dbs['origins']:
                if o.get('evid') == evid and o['orid'] not in c['orids']:
                    c['orids'].add(o['orid'])
                    c['origin_info'].append(
                        (o['orid'], o.get('lat'), o.get('lon')))
            for x in dbs['assoc']:
                if x['orid'] in c['orids']:
                    c['assoc_pairs'].add((x['arid'], x['orid']))

    def _collect_mags():
        """Netmag/stamag rows pulled in by the cascade: netmag by orid;
        stamag by orid, by parent magid, by deleted amplitude (ampid),
        or by deleted arrival (arid)."""
        c['magids'] = {int(nm['magid']) for nm in dbs.get('netmags', [])
                       if nm.get('orid') in c['orids']}
        c['stamag_keys'] = {
            (int(sm['magid']), str(sm['sta']), int(sm['arid']))
            for sm in dbs.get('stamags', [])
            if sm.get('orid') in c['orids']
            or sm.get('magid') in c['magids']
            or sm.get('ampid') in c['ampids']
            or sm.get('arid') in c['arids']}

    if trigger in ('origin', 'origerr', 'event'):
        _collect_mags()
        return c

    # ── Collect assoc pairs for arrival/wfdisc triggers ───────────────────────
    if trigger in ('wfdisc', 'arrival'):
        for x in dbs['assoc']:
            if x['arid'] in c['arids']:
                c['assoc_pairs'].add((x['arid'], x['orid']))

    # NOTE: origins/events are NEVER pulled in by arrival or wfdisc deletes,
    # even if they lose their last assoc. Origins are only deleted when the
    # analyst deletes them directly (origin/origerr/event trigger).

    # ── Amplitude rows linked to deleted arrivals ─────────────────────────────
    for amp in dbs.get('amplitudes', []):
        if amp.get('arid') in c['arids']:
            c['ampids'].add(amp['ampid'])

    _collect_mags()
    return c


def _format_cascade_text(trigger: str, rows: list[dict], c: dict) -> str:
    """Build human-readable confirmation text from a cascade preview dict."""
    lines = []

    n = len(rows)
    row = rows[0] if rows else {}
    if n > 1:
        lines.append(f"Delete {n} {trigger.capitalize()} rows\n")
    elif trigger == 'wfdisc':
        lines.append(
            f"Delete Wfdisc  sta={row.get('sta')}  chan={row.get('chan')}"
            f"  time={row.get('time')}\n")
    elif trigger == 'arrival':
        lines.append(
            f"Delete Arrival  arid={row.get('arid')}  sta={row.get('sta')}"
            f"  phase={row.get('iphase','?')}\n")
    elif trigger == 'assoc':
        lines.append(
            f"Delete Assoc  arid={row.get('arid')}  orid={row.get('orid')}\n")
    elif trigger == 'origin':
        lines.append(
            f"Delete Origin  orid={row.get('orid')}"
            f"  lat={row.get('lat')}  lon={row.get('lon')}\n")
    elif trigger == 'origerr':
        lines.append(f"Delete Origerr  orid={row.get('orid')}\n")
    elif trigger == 'event':
        lines.append(
            f"Delete Event  evid={row.get('evid')}"
            f"  prefor={row.get('prefor')}\n")

    has_cascade = False

    if c['arrival_info']:
        has_cascade = True
        lines.append(f"  • Arrivals ({len(c['arrival_info'])}):")
        for arid, sta, phase in c['arrival_info'][:6]:
            lines.append(f"      arid={arid}  {sta}  {phase}")
        if len(c['arrival_info']) > 6:
            lines.append(f"      … and {len(c['arrival_info'])-6} more")

    if c['assoc_pairs']:
        has_cascade = True
        lines.append(f"  • Assoc: {len(c['assoc_pairs'])} row(s)")

    if c.get('ampids'):
        has_cascade = True
        lines.append(f"  • Amplitude: {len(c['ampids'])} row(s)")

    if c.get('magids'):
        has_cascade = True
        lines.append(f"  • Netmag: {len(c['magids'])} row(s)")
    if c.get('stamag_keys'):
        has_cascade = True
        lines.append(f"  • Stamag: {len(c['stamag_keys'])} row(s)")

    if c['origin_info']:
        has_cascade = True
        for orid, lat, lon in c['origin_info'][:6]:
            lat_s = f"{lat:.4f}" if lat is not None else "?"
            lon_s = f"{lon:.4f}" if lon is not None else "?"
            lines.append(f"  • Origin: orid={orid}  {lat_s}°N  {lon_s}°E")
        if len(c['origin_info']) > 6:
            lines.append(f"      … and {len(c['origin_info'])-6} more")
        lines.append(f"  • Origerr: {len(c['origin_info'])} row(s)")

    n_ev_shown = 0
    for evid, action, detail in c['event_info']:
        has_cascade = True
        if action == 'delete':
            n_ev_shown += 1
            if n_ev_shown > 6:
                continue
            if trigger == 'event':
                lines.append(f"  • Event: evid={evid} deleted")
            else:
                lines.append(
                    f"  • Event: evid={evid} "
                    "(last remaining origin — deleted)")
        elif action == 'update_prefor':
            old_p, new_p = detail
            lines.append(
                f"  • Event: evid={evid}  prefor {old_p} → {new_p}"
                f" (auto-promoted to highest surviving orid)")
            lines.append(
                "    Use CSS Metadata → Event tab to change prefor if needed.")
    if n_ev_shown > 6:
        lines.append(f"      … and {n_ev_shown - 6} more event(s)")

    if not has_cascade:
        lines.append("  (no cascade — only this row will be deleted)")

    return "\n".join(lines)


def _execute_cascade(c: dict):
    """Execute cascade deletions in the correct order."""
    db = _st._db[0]
    if db is None:
        return
    db.execute_cascade(c)      # one transaction, dependency order (db.py)

    # The active origin was deleted — fall back to a surviving origin so
    # association colors stay engaged (clear only when none remain)
    if _st.state.get('orid') in c['orids']:
        _activate_fallback_origin()

    # Emit signals — handlers call _load() on all meta tabs
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        if c['arids'] or c['assoc_pairs']:
            _s.arrivals_changed.emit()
        if c['orids'] or c['evids_delete'] or c['prefor_updates']:
            _s.origin_changed.emit()
        if c['wfids']:
            _s.wfdisc_changed.emit()


def _confirm_and_cascade(trigger: str, rows,
                         yes_to_all: bool = False) -> tuple:
    """
    Preview → confirmation dialog → execute.
    `rows` may be a single row dict or a list of row dicts — a list is
    combined into ONE cascade and ONE transaction (fast bulk delete).
    Returns (confirmed: bool, yes_to_all: bool).
    """
    if isinstance(rows, dict):
        rows = [rows]
    dbs = _get_cascade_state()
    if dbs is None:
        set_status("[Metadata] No database open.")
        return False, False

    c    = _build_cascade(trigger, rows, dbs)
    text = _format_cascade_text(trigger, rows, c)

    if not yes_to_all:
        msg = QMessageBox(_st.main_window[0])
        msg.setWindowTitle("Confirm Delete")
        msg.setText(text)
        msg.setStyleSheet(
            f"QMessageBox {{ background:{theme.get('BG_PANEL')}; "
            f"color:{theme.get('FG_TEXT')}; }}"
            f"QLabel       {{ color:{theme.get('FG_TEXT')}; "
            f"font-family:Arial; font-size:12pt; }}"
            f"QCheckBox    {{ color:{theme.get('FG_TEXT')}; "
            f"font-family:Arial; font-size:12pt; }}")
        yes_btn     = msg.addButton("Yes, Delete", QMessageBox.ButtonRole.DestructiveRole)
        yes_all_btn = msg.addButton("Yes to All",  QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        msg.exec()

        clicked = msg.clickedButton()
        if clicked is yes_all_btn:
            yes_to_all = True
        elif clicked is not yes_btn:
            return False, False

    try:
        _execute_cascade(c)
    except Exception as e:
        set_status(f"[Metadata] Cascade execute error: {e}")
        return False, yes_to_all

    return True, yes_to_all


# ── Per-table cascade wrappers (returned bool lets _MetaTab count deletions) ──

def _cascade_wfdisc(rows, yes_to_all=False)  -> tuple:
    confirmed, yes_all = _confirm_and_cascade('wfdisc',  rows, yes_to_all)
    if confirmed:
        _remove_wfdisc_traces(rows if isinstance(rows, list) else [rows])
    return confirmed, yes_all


def _remove_wfdisc_traces(rows):
    """The permanent delete: drop the loaded traces (shown or hidden) behind
    deleted wfdisc rows.  Project save rebuilds wfdisc from the loaded
    traces, so a trace left in memory would bring its row straight back."""
    from ..datasources.wfdisc_source import split_chan_loc
    keys = []
    for r in rows:
        chan, loc = split_chan_loc(str(r.get('chan', '')).strip())
        keys.append((str(r.get('sta', '')).strip(), chan, loc, float(r.get('time', 0))))

    def _hit(tr):
        for sta, chan, loc, t0 in keys:
            if (tr.stats.station == sta and tr.stats.channel == chan
                    and (not loc or (tr.stats.location or '').strip() == loc)
                    and abs(float(tr.stats.starttime) - t0) < 0.5):
                return True
        return False

    unique = _st.state.get("unique_traces", [])
    hidden = _st.state.get("hidden_traces") or []
    gone = [tr for tr in unique + hidden if _hit(tr)]
    if not gone:
        return
    sids = {getattr(tr, '_slot_id', None) for tr in gone}
    _st.state["unique_traces"] = [tr for tr in unique if not _hit(tr)]
    _st.state["hidden_traces"] = [tr for tr in hidden if not _hit(tr)]
    cache = _st.state.get("cache") or {}
    _st.state["cache"] = {k: v for k, v in cache.items() if k[0] not in sids}
    sel = _st.state.get("selected_traces")
    if sel:
        sel.difference_update(sids)
    _dbg(5, f"  [Metadata] wfdisc delete removed loaded trace(s) "
            f"{[tr.id for tr in gone]}")
    try:
        from ..plot.canvas import redraw
        redraw()
        from ..picks import refresh_picks
        refresh_picks()
    except Exception as e:
        _dbg(2, f"dialogs.metadata_dialog._remove_wfdisc_traces swallowed: {e}")
    from ..signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.traces_changed.emit("append")

def _cascade_arrival(rows, yes_to_all=False) -> tuple:
    return _confirm_and_cascade('arrival', rows, yes_to_all)

def _cascade_assoc(rows, yes_to_all=False)   -> tuple:
    return _confirm_and_cascade('assoc',   rows, yes_to_all)

def _cascade_origin(rows, yes_to_all=False)  -> tuple:
    return _confirm_and_cascade('origin',  rows, yes_to_all)

def _cascade_origerr(rows, yes_to_all=False) -> tuple:
    return _confirm_and_cascade('origerr', rows, yes_to_all)

def _cascade_event(rows, yes_to_all=False)   -> tuple:
    return _confirm_and_cascade('event',   rows, yes_to_all)

# ── Dialog builder ────────────────────────────────────────────────────────────

def _build_dialog() -> QDialog:
    _refresh_theme_styles()
    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — CSS Metadata")
    from ..plot.export import install_capture
    install_capture(dlg, "metadata")
    dlg.resize(1060, 540)
    dlg.setStyleSheet(_STYLE_DIALOG)

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(6)

    # ── Header ────────────────────────────────────────────────────────────────
    hdr = QLabel("CSS 3.0 Metadata Tables  ·  double-click a cell to edit")
    hdr.setFont(QFont("Arial", 11))
    hdr.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
    outer.addWidget(hdr)

    # ── Parent tabs ───────────────────────────────────────────────────────────
    _STYLE_PARENT_TABS = (
        "QTabWidget#parentTabs::pane {"
        f"  border: 1px solid {_BORDER}; background: {_BG_PANEL};"
        "}"
        "QTabWidget#parentTabs > QTabBar::tab {"
        f"  background: {_BG_MAIN}; color: {_FG_TEXT};"
        f"  padding: 7px 24px; border: 1px solid {theme.get('BORDER_SUBTLE')}; min-width: 140px;"
        "  margin-right: 3px; font-size: 13pt; font-weight: bold;"
        "}"
        "QTabWidget#parentTabs > QTabBar::tab:selected {"
        f"  background: {_BG_PANEL}; color: {theme.get('ACCENT_LIGHT')};"
        f"  border-bottom: 3px solid {theme.get('ACCENT_LIGHT')};"
        "}"
        "QTabWidget#parentTabs > QTabBar::tab:hover {"
        f"  background: {theme.get('BG_HOVER')}; color: {_FG_TEXT};"
        "}"
    )

    parent_tabs = QTabWidget()
    parent_tabs.setObjectName("parentTabs")
    parent_tabs.setStyleSheet(_STYLE_PARENT_TABS)
    outer.addWidget(parent_tabs, stretch=1)
    # ── DB fetch helpers (always read _st._db[0] at call time) ───────────────
    def _fetch_sites():
        d = _st._db[0]; return d.get_all_sites() if d else []

    def _fetch_sitechans():
        d = _st._db[0]; return d.get_all_sitechans() if d else []

    def _fetch_sensors():
        d = _st._db[0]; return d.get_all_sensors() if d else []

    def _fetch_instruments():
        d = _st._db[0]; return d.get_all_instruments() if d else []

    def _fetch_wfdisc():
        d = _st._db[0]; return d.get_wfdisc_rows() if d else []

    def _fetch_wftags():
        d = _st._db[0]; return d.get_wftags() if d else []

    def _fetch_arrivals():
        d = _st._db[0]; return d.get_all_arrivals() if d else []

    def _fetch_origins():
        d = _st._db[0]; return d.get_origins() if d else []

    def _fetch_events():
        d = _st._db[0]; return d.get_all_events() if d else []

    def _fetch_detections():
        d = _st._db[0]; return d.get_all_detections() if d else []

    def _fetch_assoc():
        d = _st._db[0]; return d.get_all_assoc() if d else []

    def _fetch_origerr():
        d = _st._db[0]; return d.get_all_origerr() if d else []

    def _fetch_netmag():
        d = _st._db[0]; return d.get_all_netmag() if d else []

    def _fetch_stamag():
        d = _st._db[0]; return d.get_all_stamag() if d else []

    def _fetch_amplitude():
        d = _st._db[0]; return d.get_all_amplitude() if d else []

    def _delete_amplitude(row: dict):
        d = _st._db[0]
        if d is None:
            return
        d.delete_amplitude(int(row["ampid"]))
        from ..signals import _sigs_ref
        _sg = _sigs_ref()
        if _sg is not None:
            _sg.amplitudes_changed.emit()

    def _delete_netmag(row: dict):
        """Delete a netmag row + its stamag children (by magid)."""
        d = _st._db[0]
        if d is None:
            return
        d.delete_netmag(int(row["magid"]))
        from ..signals import _sigs_ref
        _sg = _sigs_ref()
        if _sg is not None:
            _sg.origin_changed.emit()

    def _delete_stamag(row: dict):
        """Delete a single stamag row; the parent netmag is left for the
        analyst to recompute."""
        d = _st._db[0]
        if d is None:
            return
        d.delete_stamag(int(row["magid"]), str(row["sta"]),
                        int(row["arid"]))
        from ..signals import _sigs_ref
        _sg = _sigs_ref()
        if _sg is not None:
            _sg.origin_changed.emit()

    def _delete_detection(row: dict):
        d = _st._db[0]
        if d is None:
            return
        d.delete_detection(str(row["sta"]), str(row["chan"]),
                           float(row["time"]), int(row["arid"]))

    # ── "Set as Preferred" action for Origin tab ──────────────────────────────
    _STYLE_PREF_BTN = (
        "QPushButton {"
        f"  background: {theme.get('BTN_PREFERRED_BG')}; "
        f"color: {theme.get('BTN_PREFERRED_FG')};"
        "  border: 1px solid rgba(240,220,60,100);"
        "  border-radius: 3px; padding: 3px 12px;"
        "}"
        f"QPushButton:hover {{ background: {theme.get('BTN_PREFERRED_HOVER')}; }}"
        "QPushButton:disabled {"
        f"  color: {_FG_DIM}; background: {_BG_TABLE};"
        f"  border-color: {theme.get('BORDER_SUBTLE')};"
        "}"
    )

    def _set_preferred_from_row(row_dict):
        db = _st._db[0]
        if db is None:
            return
        try:
            orid = int(row_dict.get('orid', -1))
            if orid < 0:
                set_status("[Metadata] No valid ORID in selected row.")
                return
            db.update_event_prefor(orid)
            set_status(f"[Metadata] ORID:{orid} set as preferred origin (prefor).")
            from ..signals import _sigs_ref
            _s = _sigs_ref()
            if _s:
                _s.origin_changed.emit()
        except Exception as e:
            set_status(f"[Metadata] Set preferred error: {e}")

    # ── Tab config lists ──────────────────────────────────────────────────────
    station_tab_configs = [
        dict(
            tab_name   = "Site",
            columns    = _SITE_COLS,
            fetch_fn   = _fetch_sites,
            save_fn    = _save_site,
            delete_fn  = None,
            insert_fn  = _insert_site,
            defaults   = _SITE_DEFAULTS,
            pk_cols    = ["sta", "ondate"],
        ),
        dict(
            tab_name   = "Sitechan",
            columns    = _SITECHAN_COLS,
            fetch_fn   = _fetch_sitechans,
            save_fn    = _save_sitechan,
            delete_fn  = _delete_sitechan,
            insert_fn  = _insert_sitechan,
            defaults   = _SITECHAN_DEFAULTS,
            pk_cols    = ["sta", "chan", "ondate"],
            cascade_confirm = True,
        ),
        dict(
            tab_name   = "Sensor",
            columns    = _SENSOR_COLS,
            fetch_fn   = _fetch_sensors,
            save_fn    = _save_sensor,
            delete_fn  = _delete_sensor,
            insert_fn  = _insert_sensor,
            defaults   = _SENSOR_DEFAULTS,
            pk_cols    = ["sta", "chan", "time"],
            cascade_confirm = True,
        ),
        dict(
            tab_name   = "Instrument",
            columns    = _INSTRUMENT_COLS,
            fetch_fn   = _fetch_instruments,
            save_fn    = _save_instrument,
            delete_fn  = _delete_instrument,
            insert_fn  = _insert_instrument,
            defaults   = _INSTRUMENT_DEFAULTS,
            pk_cols    = ["inid"],
            cascade_confirm = True,
        ),
    ]

    event_tab_configs = [
        dict(
            tab_name            = "Wfdisc",
            columns             = _WFDISC_COLS,
            fetch_fn            = _fetch_wfdisc,
            save_fn             = _save_wfdisc,
            delete_fn           = _cascade_wfdisc,
            insert_fn           = _insert_wfdisc,
            defaults            = _WFDISC_DEFAULTS,
            pk_cols             = ["wfid"],
            reload_after_insert = True,
            cascade_confirm     = True,
            time_cols           = {"time", "endtime"},   # shown as UTC, stored epoch
        ),
        dict(
            tab_name   = "Wftag",
            columns    = _WFTAG_COLS,
            fetch_fn   = _fetch_wftags,
            save_fn    = None,          # link rows: delete + insert to change
            delete_fn  = _delete_wftag,
            insert_fn  = _insert_wftag,
            defaults   = _WFTAG_DEFAULTS,
            pk_cols    = ["tagname", "tagid", "wfid"],
            reload_after_insert = True,
        ),
        dict(
            tab_name            = "Arrival",
            columns             = _ARRIVAL_COLS,
            fetch_fn            = _fetch_arrivals,
            save_fn             = _save_arrival,
            delete_fn           = _cascade_arrival,
            insert_fn           = _insert_arrival,
            defaults            = _ARRIVAL_DEFAULTS,
            pk_cols             = ["arid"],
            reload_after_insert = True,
            cascade_confirm     = True,
            time_cols           = {"time"},
        ),
        dict(
            tab_name   = "Detection",
            columns    = _DETECTION_COLS,
            fetch_fn   = _fetch_detections,
            save_fn    = None,          # provenance rows: written at pick time
            delete_fn  = _delete_detection,
            insert_fn  = None,
            defaults   = _DETECTION_DEFAULTS,
            pk_cols    = ["sta", "chan", "time", "arid"],
            time_cols  = {"time"},
        ),
        dict(
            tab_name   = "Assoc",
            columns    = _ASSOC_COLS,
            fetch_fn   = _fetch_assoc,
            save_fn    = None,
            delete_fn  = _cascade_assoc,
            insert_fn  = None,
            defaults   = _ASSOC_DEFAULTS,
            pk_cols    = ["arid", "orid"],
            cascade_confirm = True,
        ),
        dict(
            tab_name            = "Origin",
            columns             = _ORIGIN_COLS,
            fetch_fn            = _fetch_origins,
            save_fn             = _save_origin,
            delete_fn           = _cascade_origin,
            insert_fn           = _insert_origin,
            defaults            = _ORIGIN_DEFAULTS,
            pk_cols             = ["orid"],
            reload_after_insert = True,
            cascade_confirm     = True,
            time_cols           = {"time"},
            selection_action    = (
                "★  Set as Preferred",
                _STYLE_PREF_BTN,
                _set_preferred_from_row,
            ),
        ),
        dict(
            tab_name   = "Origerr",
            columns    = _ORIGERR_COLS,
            fetch_fn   = _fetch_origerr,
            save_fn    = None,
            delete_fn  = _cascade_origerr,
            insert_fn  = None,
            defaults   = _ORIGERR_DEFAULTS,
            pk_cols    = ["orid"],
            cascade_confirm = True,
        ),
        dict(
            tab_name   = "Event",
            columns    = _EVENT_COLS,
            fetch_fn   = _fetch_events,
            save_fn    = None,
            delete_fn  = _cascade_event,
            insert_fn  = None,
            defaults   = _EVENT_DEFAULTS,
            pk_cols    = ["evid"],
            cascade_confirm = True,
        ),
        dict(
            tab_name   = "Netmag",
            columns    = _NETMAG_COLS,
            fetch_fn   = _fetch_netmag,
            save_fn    = None,
            delete_fn  = _delete_netmag,
            insert_fn  = None,
            defaults   = _NETMAG_DEFAULTS,
            pk_cols    = ["magid"],
        ),
        dict(
            tab_name   = "Stamag",
            columns    = _STAMAG_COLS,
            fetch_fn   = _fetch_stamag,
            save_fn    = None,
            delete_fn  = _delete_stamag,
            insert_fn  = None,
            defaults   = _STAMAG_DEFAULTS,
            pk_cols    = ["magid", "sta", "arid"],
        ),
        dict(
            tab_name   = "Amplitude",
            columns    = _AMPLITUDE_COLS,
            fetch_fn   = _fetch_amplitude,
            save_fn    = None,
            delete_fn  = _delete_amplitude,
            insert_fn  = None,
            defaults   = _AMPLITUDE_DEFAULTS,
            pk_cols    = ["ampid"],
        ),
    ]

    # ── Build nested child tabs and store all MetaTab refs ────────────────────
    dlg._meta_tabs = []

    def _make_group(configs, parent_widget):
        child_tabs = QTabWidget()
        child_tabs.setStyleSheet(_STYLE_TABS)
        grp_layout = QVBoxLayout(parent_widget)
        grp_layout.setContentsMargins(0, 4, 0, 0)
        grp_layout.setSpacing(0)
        grp_layout.addWidget(child_tabs)
        for cfg in configs:
            tab_widget = _MetaTab(**cfg)
            child_tabs.addTab(tab_widget, cfg["tab_name"])
            dlg._meta_tabs.append(tab_widget)
        return child_tabs

    sta_widget = QWidget()
    sta_widget.setStyleSheet(f"background:{_BG_PANEL};")
    sta_tabs = _make_group(station_tab_configs, sta_widget)
    parent_tabs.addTab(sta_widget, "📡  Sensor Metadata")

    # ── Network tab (derived, read-only) ──────────────────────────────────────
    # CSS 3.0 has a `network` table, but GWV derives this view live from the
    # loaded traces + StationXML inventory rather than persisting rows.
    net_widget = QWidget()
    net_widget.setStyleSheet(f"background:{_BG_PANEL};")
    net_layout = QVBoxLayout(net_widget)
    net_layout.setContentsMargins(6, 6, 6, 6)
    net_layout.setSpacing(5)

    net_hdr = QLabel("Networks — read-only, derived from loaded traces and "
                     "StationXML inventory.")
    net_hdr.setFont(QFont("Arial", 10))
    net_hdr.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
    net_layout.addWidget(net_hdr)

    _NET_COLS = ["net", "netname", "nsta", "nchan", "samprates (Hz)",
                 "data start", "data end", "inv stas", "stations"]
    net_table = QTableWidget()
    net_table.setColumnCount(len(_NET_COLS))
    net_table.setHorizontalHeaderLabels(_NET_COLS)
    net_table.setFont(QFont("Arial", 10))
    net_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    net_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    net_table.setStyleSheet(
        f"QTableWidget {{ background:{_BG_TABLE}; color:{_FG_TEXT}; "
        f"  border:none; gridline-color:{_BORDER}; }}"
        f"QHeaderView::section {{ background:{_BG_PANEL}; color:{_FG_DIM}; "
        f"  border:none; padding:2px 4px; }}")
    net_table.verticalHeader().setVisible(False)
    net_table.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.ResizeToContents)
    net_table.horizontalHeader().setStretchLastSection(True)
    net_layout.addWidget(net_table, stretch=1)

    def _load_network_tab():
        """Derive one row per unique network from loaded traces + inventory."""
        net_table.setRowCount(0)
        traces = _st.state.get("unique_traces") or []
        inv = _st._inventory[0]

        nets: dict[str, dict] = {}
        for tr in traces:
            net = (tr.stats.network or "").strip() or "-"
            d = nets.setdefault(net, dict(
                stas=set(), chans=set(), srs=set(), t0=None, t1=None))
            d["stas"].add(tr.stats.station)
            loc = (tr.stats.location or "").strip()
            d["chans"].add(f"{tr.stats.station}.{tr.stats.channel}"
                           + (f".{loc}" if loc else ""))
            d["srs"].add(float(tr.stats.sampling_rate))
            if d["t0"] is None or tr.stats.starttime < d["t0"]:
                d["t0"] = tr.stats.starttime
            if d["t1"] is None or tr.stats.endtime > d["t1"]:
                d["t1"] = tr.stats.endtime

        # Inventory-side info: description + station count per net code.
        inv_desc: dict[str, str] = {}
        inv_nsta: dict[str, int] = {}
        if inv is not None:
            for n in inv.networks:
                code = (n.code or "").strip() or "-"
                if not inv_desc.get(code):
                    inv_desc[code] = n.description or ""
                inv_nsta[code] = inv_nsta.get(code, 0) + len(n.stations)
                # Inventory-only networks (metadata loaded, no traces)
                nets.setdefault(code, dict(
                    stas=set(), chans=set(), srs=set(), t0=None, t1=None))

        def _fmt_sr(srs):
            return ", ".join(f"{s:g}" for s in sorted(srs))

        net_table.setRowCount(len(nets))
        for row_idx, net in enumerate(sorted(nets)):
            d = nets[net]
            vals = [
                net,
                inv_desc.get(net, ""),
                str(len(d["stas"])),
                str(len(d["chans"])),
                _fmt_sr(d["srs"]),
                str(d["t0"])[:19] if d["t0"] is not None else "-",
                str(d["t1"])[:19] if d["t1"] is not None else "-",
                str(inv_nsta.get(net, "-")),
                ", ".join(sorted(d["stas"])),
            ]
            for col_idx, val in enumerate(vals):
                net_table.setItem(row_idx, col_idx, QTableWidgetItem(val))

        net_total_lbl.setText(f"{len(nets)} unique network(s)")

    net_btn_row = QWidget()
    net_btn_row.setStyleSheet(f"background:{_BG_PANEL};")
    nbl = QHBoxLayout(net_btn_row)
    nbl.setContentsMargins(0, 0, 0, 0)
    net_total_lbl = QLabel("")
    net_total_lbl.setFont(QFont("Arial", 10))
    net_total_lbl.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
    nbl.addWidget(net_total_lbl)
    nbl.addStretch()
    net_refresh_btn = QPushButton("Refresh")
    net_refresh_btn.setFont(QFont("Arial", 11))
    net_refresh_btn.setStyleSheet(_STYLE_BTN)
    net_refresh_btn.setToolTip(
        "Re-derive network rows from the currently loaded traces and inventory.")
    net_refresh_btn.clicked.connect(_load_network_tab)
    nbl.addWidget(net_refresh_btn)
    net_layout.addWidget(net_btn_row)

    sta_tabs.addTab(net_widget, "Network")

    def _on_sta_tab_changed(idx):
        if sta_tabs.tabText(idx) == "Network":
            _load_network_tab()

    sta_tabs.currentChanged.connect(_on_sta_tab_changed)
    _load_network_tab()

    evt_widget = QWidget()
    evt_widget.setStyleSheet(f"background:{_BG_PANEL};")
    _make_group(event_tab_configs, evt_widget)
    parent_tabs.addTab(evt_widget, "🌍  Data & Analysis")

    # ── Trace Provenance tab (read-only) ─────────────────────────────────────
    prov_widget = QWidget()
    prov_widget.setStyleSheet(f"background:{_BG_PANEL};")
    prov_layout = QVBoxLayout(prov_widget)
    prov_layout.setContentsMargins(4, 4, 4, 4)
    prov_layout.setSpacing(4)

    prov_hdr = QLabel("Trace provenance — read-only.  "
                      "Saved automatically when the project is saved.")
    prov_hdr.setFont(QFont("Arial", 10))
    prov_hdr.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
    prov_layout.addWidget(prov_hdr)

    _PROV_COLS = [
        "slot_id", "wfid", "sta", "chan", "net", "loc",
        "starttime", "endtime", "npts", "samprate",
        "source_file", "source_type",
        "freqmin", "freqmax", "resp_removed", "resp_output",
        "scale", "visible", "stla", "stlo", "stel", "checksum",
    ]
    prov_table = QTableWidget()
    prov_table.setColumnCount(len(_PROV_COLS))
    prov_table.setHorizontalHeaderLabels(_PROV_COLS)
    prov_table.setFont(QFont("Arial", 10))
    prov_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    prov_table.setStyleSheet(
        f"QTableWidget {{ background:{_BG_TABLE}; color:{_FG_TEXT}; "
        f"  border:none; gridline-color:{_BORDER}; }}"
        f"QHeaderView::section {{ background:{_BG_PANEL}; color:{_FG_DIM}; "
        f"  border:none; padding:2px 4px; }}")
    prov_table.verticalHeader().setVisible(False)
    prov_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    prov_layout.addWidget(prov_table, stretch=1)

    def _load_provenance_tab():
        """Populate the provenance table from the current project."""
        prov_table.setRowCount(0)
        proj = _st._project[0]
        if proj is None:
            return
        from ..analysis.project import load_provenance
        prov = load_provenance(proj)
        slots = prov.get("slots", [])
        prov_table.setRowCount(len(slots))
        for row_idx, slot in enumerate(slots):
            for col_idx, col_name in enumerate(_PROV_COLS):
                val = slot.get(col_name, "")
                # Format epoch times as readable strings
                if col_name in ("starttime", "endtime") and isinstance(val, (int, float)) and val > 0:
                    try:
                        from obspy import UTCDateTime
                        val = str(UTCDateTime(val))[:19]
                    except Exception:
                        pass
                item = QTableWidgetItem(str(val))
                prov_table.setItem(row_idx, col_idx, item)

    # Refresh button
    prov_refresh_btn = QPushButton("Refresh")
    prov_refresh_btn.setFont(QFont("Arial", 10))
    prov_refresh_btn.setStyleSheet(_STYLE_BTN)
    prov_refresh_btn.setToolTip("Re-read the trace provenance records from the project.")
    prov_refresh_btn.clicked.connect(_load_provenance_tab)
    prov_layout.addWidget(prov_refresh_btn)

    # Load on tab switch
    def _on_parent_tab_changed(idx):
        if parent_tabs.tabText(idx).startswith("🔗"):
            _load_provenance_tab()

    parent_tabs.currentChanged.connect(_on_parent_tab_changed)

    parent_tabs.addTab(prov_widget, "🔗  Trace Provenance")

    # ── Source Mechanisms tab ─────────────────────────────────────────────────
    focal_widget = QWidget()
    focal_widget.setStyleSheet(f"background:{_BG_PANEL};")
    focal_layout = QVBoxLayout(focal_widget)
    focal_layout.setContentsMargins(4, 4, 4, 4)
    focal_layout.setSpacing(4)

    focal_hdr = QLabel("Source mechanisms — from bulletins, USGS, or GWV first-motion solutions.  "
                        "Select a row and click Plot Beachball.")
    focal_hdr.setFont(QFont("Arial", 10))
    focal_hdr.setStyleSheet(f"color:{_FG_DIM}; background:{_BG_PANEL};")
    focal_layout.addWidget(focal_hdr)

    _FM_COLS = ["FOCID", "ORID", "Strike1", "Dip1", "Rake1",
                "Strike2", "Dip2", "Rake2",
                "Scalar Moment", "Method", "Auth",
                "Velocity model", "Criterion", "N pol", "Errors"]
    fm_table = QTableWidget()
    fm_table.setColumnCount(len(_FM_COLS))
    fm_table.setHorizontalHeaderLabels(_FM_COLS)
    fm_table.setFont(QFont("Arial", 10))
    fm_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    fm_table.setSelectionBehavior(QTableWidget.SelectRows)
    fm_table.setStyleSheet(
        f"QTableWidget {{ background:{_BG_TABLE}; color:{_FG_TEXT}; "
        f"  border:none; gridline-color:{_BORDER}; }}"
        f"QHeaderView::section {{ background:{_BG_PANEL}; color:{_FG_DIM}; "
        f"  border:none; padding:2px 4px; }}")
    fm_table.verticalHeader().setVisible(False)
    fm_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    focal_layout.addWidget(fm_table, stretch=1)

    _fm_data_cache = [None]   # list of mechanism dicts from JSON

    def _load_focal_tab():
        fm_table.setRowCount(0)
        # Project file + unsaved session mechanisms, minus pending deletes —
        # one row per focid (an origin may have several solutions).
        from ..analysis.focal import all_mechanisms
        mechs = sorted(all_mechanisms(), key=lambda m: (m.get("orid", 0), m.get("focid", 0)))
        _fm_data_cache[0] = mechs
        fm_table.setRowCount(len(mechs))
        def _ang(m, k):
            v = m.get(k, -999)
            return f"{v:.0f}" if v not in (None, -999) else ""
        for row_idx, m in enumerate(mechs):
            sm = m.get("scalar_moment")
            vals = [str(m.get("focid", "")), str(m.get("orid", "")),
                    _ang(m, 'strike1'), _ang(m, 'dip1'), _ang(m, 'rake1'),
                    _ang(m, 'strike2'), _ang(m, 'dip2'), _ang(m, 'rake2'),
                    f"{sm:.2e}" if sm else "",
                    str(m.get("method", "")), str(m.get("auth", "")),
                    str(m.get("velocity_model", "")), str(m.get("criterion", "")),
                    str(m.get("n_polarities", "")), str(m.get("n_errors", ""))]
            for c, v in enumerate(vals):
                fm_table.setItem(row_idx, c, QTableWidgetItem(v))

    def _plot_beachball():
        mechs = _fm_data_cache[0]
        if not mechs:
            return
        sel = fm_table.currentRow()
        if sel < 0 or sel >= len(mechs):
            return
        m = mechs[sel]
        if m.get("strike1", -999) == -999:
            return
        try:
            from ..analysis.focal import render_beachball
            png_bytes = render_beachball(m, size=500, dpi=120)

            # Show in a popup dialog
            from PySide6.QtWidgets import QDialog as _QD, QVBoxLayout as _QV
            from PySide6.QtGui import QPixmap
            from PySide6.QtCore import Qt as _Qt
            popup = _QD(dlg)
            popup.setWindowTitle(f"Event Mechanism — ORID:{m.get('orid','?')}")
            popup.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
            popup.resize(520, 560)
            _pl = _QV(popup)
            _img_lbl = QLabel()
            pix = QPixmap()
            pix.loadFromData(png_bytes)
            _img_lbl.setPixmap(pix)
            _img_lbl.setAlignment(_Qt.AlignmentFlag.AlignCenter)
            _pl.addWidget(_img_lbl)

            # P/T axis info below the image
            _info_parts = []
            for ax_name, label in [('p_axis', 'P'), ('t_axis', 'T'), ('n_axis', 'N')]:
                ax = m.get(ax_name)
                if ax and ax.get('azimuth', -999) != -999:
                    _info_parts.append(
                        f"{label}-axis: az={ax['azimuth']:.0f}°  "
                        f"pl={ax.get('plunge', 0):.0f}°")
            if _info_parts:
                _info = QLabel("    ".join(_info_parts))
                _info.setFont(QFont("Arial", 10))
                _info.setStyleSheet(
                    f"color:{theme.get('FG_DIM')}; "
                    f"background:{theme.get('BG_PANEL')};")
                _info.setAlignment(_Qt.AlignmentFlag.AlignCenter)
                _pl.addWidget(_info)

            popup.show()
        except Exception as exc:
            print(f"  beachball plot: {exc}")

    fm_btn_row = QWidget()
    fm_btn_row.setStyleSheet(f"background:{_BG_PANEL};")
    _fbl = QHBoxLayout(fm_btn_row); _fbl.setContentsMargins(0, 0, 0, 0)
    _fb_refresh = QPushButton("Refresh")
    _fb_refresh.setFont(QFont("Arial", 10))
    _fb_refresh.setStyleSheet(_STYLE_BTN)
    _fb_refresh.clicked.connect(_load_focal_tab)
    _fbl.addWidget(_fb_refresh)
    _fb_plot = QPushButton("Plot Beachball")
    _fb_plot.setFont(QFont("Arial", 10, QFont.Weight.Bold))
    _fb_plot.setStyleSheet(
        f"QPushButton {{ background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; border:none; "
        f"border-radius:3px; padding:4px 12px; }}"
        f"QPushButton:hover {{ background:{theme.get('ACCENT_HOVER')}; }}")
    _fb_plot.setToolTip(
        "Render the beachball for the selected mechanism.  Uses the full\n"
        "moment tensor when present (shows non-double-couple components),\n"
        "otherwise the double couple from the nodal planes.")
    _fb_plot.clicked.connect(_plot_beachball)

    def _fetch_usgs():
        db = _st._db[0]
        if db is None:
            return
        from ..analysis.focal import fetch_usgs_mechanisms, add_mechanisms
        from PySide6.QtWidgets import QApplication
        have = {(m.get("orid"), m.get("auth"), round(float(m.get("strike1", 0)), 1))
                for m in (_fm_data_cache[0] or [])}
        n_new, n_ev, msgs = 0, 0, []
        for o in db.get_origins():
            _fb_usgs.setText(f"Fetching ORID:{o['orid']}…"); QApplication.processEvents()
            try:
                got, eid = fetch_usgs_mechanisms(o['lat'], o['lon'], o['time'], o['orid'])
            except Exception as exc:
                msgs.append(f"ORID:{o['orid']} failed ({exc})")
                continue
            if eid:
                n_ev += 1
            fresh = []
            for m in got:
                k = (m.get("orid"), m.get("auth"), round(float(m.get("strike1", 0)), 1))
                if k not in have:
                    fresh.append(m); have.add(k)
            add_mechanisms(fresh)
            n_new += len(fresh)
        _fb_usgs.setText("Fetch from USGS")
        _load_focal_tab()
        print(f"  [FOCAL] USGS: {n_ev} matching event(s), {n_new} new mechanism(s)"
              + (f"; {'; '.join(msgs)}" if msgs else ""))
        _fb_usgs.setToolTip(f"Last fetch: {n_ev} matching USGS event(s), "
                            f"{n_new} new mechanism(s).")

    _fb_usgs = QPushButton("Fetch from USGS")
    _fb_usgs.setFont(QFont("Arial", 10))
    _fb_usgs.setStyleSheet(_STYLE_BTN)
    _fb_usgs.setToolTip(
        "For every origin in the database, find the matching USGS ComCat event\n"
        "(±30 s, 0.5°) and import its moment-tensor / focal-mechanism products.\n"
        "Saved to the project on Save Project.")
    _fb_usgs.clicked.connect(_fetch_usgs)
    _fbl.addWidget(_fb_plot)
    _fbl.addWidget(_fb_usgs)

    def _delete_mech():
        mechs = _fm_data_cache[0] or []
        rows = sorted({i.row() for i in fm_table.selectedIndexes()})
        sel = [mechs[r] for r in rows if 0 <= r < len(mechs)]
        if not sel:
            return
        from PySide6.QtWidgets import QMessageBox as _QMB
        ids = ", ".join(str(m.get("focid")) for m in sel)
        if _QMB.question(dlg, "Delete mechanism",
                         f"Delete FOCID {ids}?  (Applied to the project on Save Project.)"
                         ) != _QMB.StandardButton.Yes:
            return
        from ..analysis.focal import delete_mechanism
        for m in sel:
            delete_mechanism(m.get("focid"))
        _load_focal_tab()

    _fb_del = QPushButton("Delete")
    _fb_del.setFont(QFont("Arial", 10))
    _fb_del.setStyleSheet(_STYLE_BTN)
    _fb_del.setToolTip("Delete the selected mechanism(s) by FOCID.  Nothing changes on\n"
                       "disk until Save Project (Discard undoes it).")
    _fb_del.clicked.connect(_delete_mech)
    _fbl.addWidget(_fb_del)
    _fbl.addStretch()
    focal_layout.addWidget(fm_btn_row)

    # Lazy-load on tab switch
    def _on_parent_tab_focal(idx):
        if parent_tabs.tabText(idx).startswith("🏐"):
            _load_focal_tab()

    parent_tabs.currentChanged.connect(_on_parent_tab_focal)
    parent_tabs.addTab(focal_widget, "🏐  Source Mechanism")

    # ── Close button ──────────────────────────────────────────────────────────
    bot_row = QWidget()
    bot_row.setStyleSheet(f"background:{_BG_PANEL};")
    bl = QHBoxLayout(bot_row)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.addStretch()
    close_btn = QPushButton("Close")
    close_btn.setFont(QFont("Arial", 11))
    close_btn.setStyleSheet(_STYLE_BTN)
    close_btn.clicked.connect(dlg.close)
    bl.addWidget(close_btn)
    outer.addWidget(bot_row)

    return dlg


# ── Public entry point ────────────────────────────────────────────────────────

def refresh_meta_tabs(names):
    """Reload the named tabs (e.g. {'Origin', 'Origerr', 'Assoc'}) in the
    open Metadata dialog so external DB writes (locator Accept, …) show
    up immediately.  No-op when the dialog is closed."""
    dlg = _dlg_ref[0]
    if dlg is None:
        return
    try:
        for t in getattr(dlg, '_meta_tabs', []):
            if t._tab_name in names:
                t._load()
    except RuntimeError:
        _dlg_ref[0] = None   # underlying C++ object was deleted


def metadata_dialog():
    """
    Open the CSS metadata dialog, or raise it if already open.

    Uses the module-level _dlg_ref list to prevent duplicate instances.
    The dialog is non-modal (show()) so the analyst can keep it open
    while continuing to work in the main window.
    """
    if _dlg_ref[0] is not None:
        try:
            _dlg_ref[0].raise_()
            _dlg_ref[0].activateWindow()
            return
        except RuntimeError:
            # Underlying C++ object was deleted
            _dlg_ref[0] = None

    db = _st._db[0]
    if db is None:
        set_status("[Metadata] No database open — open a project first.")
        return

    dlg = _build_dialog()
    _dlg_ref[0] = dlg

    def _on_close():
        _dlg_ref[0] = None

    dlg.finished.connect(_on_close)
    dlg.show()
