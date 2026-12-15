# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/event_dialog.py — "Set Event" dialog.

Allows the user to set or clear the earthquake / event parameters
(origin time, lat/lon, label) that are used to sort traces by distance.
"""
from gwv.constants import dbg as _dbg
import os

from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..actions import set_event, clear_event
from ..signals import _sigs_ref


def set_event_dialog():
    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Set / Load Origin(s)")
    dlg.setFixedSize(400, 330)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    layout = QGridLayout(dlg)
    layout.setContentsMargins(12, 12, 12, 12)
    layout.setSpacing(8)

    # Format the current event_time for display, if set
    _t_default = (str(UTCDateTime(float(_st.state["event_time"])))[:19]
                  if _st.state["event_time"] is not None else "")

    fields = {}
    rows = [
        ("Event label:",     "event_label", _st.state["event_label"] or ""),
        ("Latitude (°N):",   "lat",  str(_st.state["event_lat"]) if _st.state["event_lat"]  is not None else ""),
        ("Longitude (°E):",  "lon",  str(_st.state["event_lon"]) if _st.state["event_lon"]  is not None else ""),
        ("Origin time UTC:", "time", _t_default),
        ("Depth (km):",      "depth", str(_st.state.get("event_depth") or 0.0)),
    ]
    mono9 = QFont("Arial", 12)
    for r, (lbl_txt, key, default) in enumerate(rows):
        lbl = QLabel(lbl_txt)
        lbl.setFont(mono9)
        lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(lbl, r, 0)
        entry = QLineEdit(default)
        _in_bg = theme.get("BG_INPUT")
        entry.setStyleSheet(
            f"background:{_in_bg}; color:{theme.fg_for(_in_bg)}; "
            f"border:none; padding:3px;")
        entry.setFont(mono9)
        if key == "time":
            entry.setPlaceholderText("YYYY-MM-DDTHH:MM:SS")
        layout.addWidget(entry, r, 1)
        fields[key] = entry

    def _clear_arrival_items():
        """Remove per-station arrival markers from canvas → arrivals_changed."""
        for sta in list(_st.state["arrivals"].keys()):
            item = _st.state["arrivals"].pop(sta)
            if item is not None and _st.state.get("canvas"):
                _st.state["canvas"].removeItem(item)
        s = _sigs_ref()
        if s:
            s.arrivals_changed.emit()

    def apply():
        try:
            lat_s   = fields["lat"].text().strip()
            lon_s   = fields["lon"].text().strip()
            time_s  = fields["time"].text().strip()
            depth_s = fields["depth"].text().strip()
            _clear_arrival_items()
            # set_event emits origin_changed — the app-level subscriber
            # re-sorts lanes, retitles, redraws, and updates the map.
            set_event(float(lat_s) if lat_s else None,
                      float(lon_s) if lon_s else None,
                      UTCDateTime(time_s) if time_s else None,
                      fields["event_label"].text().strip(),
                      float(depth_s) if depth_s else 0.0)
            # Persist origin to DB; upsert=True so the user can refine
            # the event without creating duplicate rows.
            try:
                from ..trace_io import _maybe_add_origin_to_db
                _maybe_add_origin_to_db(upsert=True)
            except Exception as e:
                _dbg(2, f"dialogs.event_dialog.apply swallowed: {e}")
            dlg.accept()
        except Exception as e:
            err = QLabel(f"Error: {e}")
            err.setStyleSheet(f"color:{theme.get('FG_ERROR')};")
            layout.addWidget(err, 8, 0, 1, 2)

    def clear_event_clicked():
        orid = _st.state.get("orid")
        if orid is not None and _st._db[0] is not None:
            # Clear Event DELETES the active origin — never without asking
            from PySide6.QtWidgets import QMessageBox
            r = QMessageBox.question(
                dlg, "Delete origin?",
                f"Clear Event deletes ORID {orid} from the database: its "
                f"origin and event rows, associations, error ellipse and "
                f"magnitudes.  Arrivals (picks) are kept.\n\n"
                f"With a project open you can still undo this by closing "
                f"without saving.  Without a project it is permanent.\n\n"
                f"Delete ORID {orid}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if r != QMessageBox.StandardButton.Yes:
                return
        _clear_arrival_items()
        clear_event()           # emits origin_changed
        dlg.accept()

    btn_row = QWidget()
    btn_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bl = QHBoxLayout(btn_row)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.setSpacing(8)
    for txt, fn, bg in [("Apply", apply, theme.get("SUCCESS")),
                         ("Clear Event", clear_event_clicked, theme.get("FG_DISABLED")),
                         ("Cancel", dlg.reject, theme.get("BG_INPUT"))]:
        b = QPushButton(txt)
        b.setStyleSheet(f"background:{bg}; color:{theme.fg_for(bg)}; "
                        f"border:none; padding:4px 10px;")
        b.setFont(mono9)
        b.clicked.connect(fn)
        bl.addWidget(b)
    layout.addWidget(btn_row, 5, 0, 1, 2)

    # ── Load Origin(s) from File — bulk import into the event bar ────────────
    sep = QWidget()
    sep.setFixedHeight(1)
    sep.setStyleSheet(f"background:{theme.get('BORDER')};")
    layout.addWidget(sep, 6, 0, 1, 2)

    def _load_origins_from_file():
        db = _st._db[0]
        if db is None:
            err = QLabel("Open or save a project first — origins live in "
                         "the project database.")
            err.setWordWrap(True)
            err.setStyleSheet(f"color:{theme.get('FG_ERROR')};")
            layout.addWidget(err, 8, 0, 1, 2)
            return
        from PySide6.QtWidgets import QFileDialog
        from ..constants import DEFAULT_DIR
        path, _ = QFileDialog.getOpenFileName(
            dlg, "Load Origin List", DEFAULT_DIR,
            "Text files (*.txt *.csv *.dat);;All files (*)")
        if not path:
            return
        added = dupes = bad = 0
        try:
            existing = [float(r.get('time') or 0) for r in db.get_origins()]
        except Exception:
            existing = []
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                toks = line.replace(",", " ").split()
                if len(toks) < 3:
                    bad += 1
                    continue
                try:
                    _t_tok = toks[0]
                    try:
                        t_ep = float(UTCDateTime(_t_tok))
                    except Exception:
                        t_ep = float(_t_tok)          # epoch seconds
                    lat = float(toks[1])
                    lon = float(toks[2])
                    depth = float(toks[3]) if len(toks) > 3 else 0.0
                    mag = float(toks[4]) if len(toks) > 4 else None
                except Exception as e:
                    _dbg(2, f"origin list: bad line {line!r}: {e}")
                    bad += 1
                    continue
                # Same 30 s dedupe rule as _maybe_add_origin_to_db — safe
                # to re-load the same file without duplicating rows.
                if any(abs(t_ep - t0) < 30.0 for t0 in existing):
                    dupes += 1
                    continue
                try:
                    netmags = ([{"magtype": "mb", "magnitude": mag,
                                 "uncertainty": None, "nsta": 0,
                                 "auth": "list", "net": "-"}]
                               if mag is not None else None)
                    db.import_bulletin_event(
                        {"lat": lat, "lon": lon, "depth": depth,
                         "time": t_ep, "auth": "list",
                         "mb": mag if mag is not None else -999.0},
                        [], [], netmags)
                    existing.append(t_ep)
                    added += 1
                except Exception as e:
                    _dbg(1, f"origin list: DB insert failed: {e}")
                    bad += 1
        bar = _st._event_bar[0]
        if bar is not None:
            bar.refresh()
        cv = _st.state.get("canvas")
        if cv is not None:
            note = f"Loaded {added} origin(s) from {os.path.basename(path)}"
            if dupes:
                note += f"  ({dupes} duplicate(s) skipped)"
            if bad:
                note += f"  ({bad} bad line(s) skipped)"
            cv.set_status(note)
        dlg.accept()

    load_row = QWidget()
    load_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    ll = QHBoxLayout(load_row)
    ll.setContentsMargins(0, 6, 0, 0)
    load_btn = QPushButton("Load Origin(s) from File…")
    _acc = theme.get("ACCENT")
    load_btn.setStyleSheet(
        f"background:{_acc}; color:{theme.fg_for(_acc)}; "
        f"border:none; padding:6px 10px;")
    load_btn.setFont(mono9)
    load_btn.setMinimumWidth(240)
    load_btn.setToolTip(
        "Import a plain-text event list into the event bar.\n"
        "One event per line, whitespace- or comma-separated:\n\n"
        "    time  lat  lon  [depth_km]  [mag]\n\n"
        "time: ISO (2024-05-12T00:24:40) or epoch seconds\n"
        "lat/lon: decimal degrees (°N / °E)\n"
        "Lines starting with # are ignored.\n\n"
        "Example:\n"
        "  2024-05-12T00:24:40  19.85  -76.32  10  5.7\n"
        "  2024-06-03T14:02:11  35.10  -117.60\n\n"
        "Then click an event card and Load Event — the FDSN\n"
        "download dialog pre-fills lat/lon/time from it.")
    ll.addStretch()
    ll.addWidget(load_btn)
    ll.addStretch()
    load_btn.clicked.connect(_load_origins_from_file)
    layout.addWidget(load_row, 7, 0, 1, 2)
    dlg.exec()
