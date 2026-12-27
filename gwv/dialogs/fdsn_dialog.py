# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/fdsn_dialog.py — FDSN bulk waveform + inventory download dialog.

Presents a form to choose a data center, SEED codes, optional spatial
filter, time window, and channel cap.  Clicking Download fetches the
station inventory first (no waveforms), then opens the same
channel-availability selection window used by the bulletin importer so
the user checks exactly which channels to fetch.  The selected channels
download in a background thread and signals update the main window on
completion.
"""
from gwv.constants import dbg as _dbg
import os
import threading

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
from obspy import UTCDateTime, Stream
from ..datasources.fdsn_client import make_fdsn_client
from obspy.geodetics import locations2degrees
from datetime import datetime, timezone

from .. import state as _st
from .. import theme
from ..constants import _FDSN_CLIENTS, DEBUG
from ..dsp import build_unique_traces
from ..signals import _sigs_ref, connect_until_closed
from ..trace_io import _extract_sac_metadata, _maybe_add_origin_to_db



_fdsn_dlg = [None]   # the open download dialog (one at a time)


def download_data_dialog(prefill_station=None, prefill_start=None,
                         prefill_end=None):
    # NON-modal (like the bulletin downloader): an application-modal
    # exec() here — and the channel-selection window inheriting it —
    # froze the map opened by "Send to Map" (no buttons, no close, stuck
    # behind other windows).  The selection window disables this dialog
    # itself while it is open, so the flow cannot be re-entered.
    old = _fdsn_dlg[0]
    if old is not None:
        try:
            if not (prefill_station or prefill_start or prefill_end):
                old.raise_()
                old.activateWindow()
                return
            old.close()                 # a pre-filled request replaces it
        except RuntimeError:
            pass
        _fdsn_dlg[0] = None
    dlg = QDialog(_st.main_window[0])
    _fdsn_dlg[0] = dlg
    dlg.finished.connect(lambda *_: _fdsn_dlg.__setitem__(0, None))
    dlg.setWindowTitle("Download from FDSN")
    dlg.setMinimumWidth(460)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    layout = QGridLayout(dlg)
    layout.setContentsMargins(14, 14, 14, 14)
    layout.setSpacing(7)
    layout.setColumnStretch(1, 1)

    mono = QFont("Arial", 12)

    def _lbl(text):
        w = QLabel(text)
        w.setFont(mono)
        w.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return w

    def _entry(default, placeholder=""):
        e = QLineEdit(default)
        _in_bg = theme.get("BG_INPUT")
        e.setStyleSheet(
            f"background:{_in_bg}; color:{theme.fg_for(_in_bg)}; "
            f"border:none; padding:3px;")
        e.setFont(mono)
        if placeholder:
            e.setPlaceholderText(placeholder)
        return e

    def _sep_row(row, label=""):
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color:{theme.get('BORDER')};")
        layout.addWidget(sep, row, 0, 1, 2)

    # ── Data center ──────────────────────────────────────────────────────────
    layout.addWidget(_lbl("Data center:"), 0, 0)
    dc_box = QComboBox()
    for _name, _desc in _FDSN_CLIENTS:
        dc_box.addItem(f"{_name} - {_desc}", _name)
    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    dc_box.setStyleSheet(
        f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:3px; }}"
        f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}"
    )
    dc_box.setFont(mono)
    dc_box.setToolTip(
        "FDSN web-service data center to query.  Networks are not\n"
        "mirrored everywhere \u2014 if a search comes back empty, try\n"
        "another center (EARTHSCOPE, the former IRIS DMC, has the\n"
        "broadest holdings).")
    layout.addWidget(dc_box, 0, 1)

    # ── SEED codes ───────────────────────────────────────────────────────────
    _sep_row(1)
    fields = {}
    seed_rows = [
        (2,  "Network:",    "network",   "*",               "e.g.  IU,US,IM  or  *"),
        (3,  "Station:",    "station",   "*",               "e.g.  ANMO  or  *"),
        (4,  "Channel:",    "channel",   "BDF,HDF,BHZ,HHZ", "e.g.  BH?,BDF"),
        (5,  "Location:",   "location",  "*",               "e.g.  00,10  or  *"),
    ]
    _seed_tips = {
        "network":  "SEED network code(s), comma-separated.  Wildcards ? and *\n"
                    "are accepted (e.g. IU,US,IM or *).",
        "station":  "SEED station code(s), comma-separated, wildcards OK.",
        "channel":  "SEED channel code(s), comma-separated, wildcards OK\n"
                    "(e.g. BH? = all broadband high-gain components).",
        "location": "SEED location code(s) \u2014 blank codes are '--' at some\n"
                    "centers; * matches everything.",
    }
    for row, lbl_text, key, default, ph in seed_rows:
        layout.addWidget(_lbl(lbl_text), row, 0)
        fields[key] = _entry(default, ph)
        fields[key].setToolTip(_seed_tips[key])
        layout.addWidget(fields[key], row, 1)

    # ── Spatial filter ────────────────────────────────────────────────────────
    _sep_row(6)
    _coord_note = QLabel(
        "Upon the first download, if coordinates are provided and no origin is "
        "yet set, they will be saved as the session origin. "
        "The origin persists until changed via Set Origin or the metadata table."
    )
    _coord_note.setFont(QFont("Arial", 10))
    _coord_note.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    _coord_note.setWordWrap(True)
    layout.addWidget(_coord_note, 7, 0, 1, 2)

    layout.addWidget(_lbl("Center lat °N:"), 8, 0)
    _lat_d = str(_st.state["event_lat"]) if _st.state["event_lat"] is not None else ""
    fields["lat"] = _entry(_lat_d, "leave blank for no spatial filter")
    _spatial_tip = (
        "Center of the station search circle.  Both lat and lon must be\n"
        "given to activate the spatial filter; also used as the\n"
        "distance-column reference in the channel-selection window.")
    fields["lat"].setToolTip(_spatial_tip)
    layout.addWidget(fields["lat"], 8, 1)

    layout.addWidget(_lbl("Center lon °E:"), 9, 0)
    _lon_d = str(_st.state["event_lon"]) if _st.state["event_lon"] is not None else ""
    fields["lon"] = _entry(_lon_d)
    fields["lon"].setToolTip(_spatial_tip)
    layout.addWidget(fields["lon"], 9, 1)

    layout.addWidget(_lbl("Max radius km:"), 10, 0)
    fields["maxrad"] = _entry("500")
    fields["maxrad"].setToolTip(
        "Outer radius of the station search circle, in km from the center.")
    layout.addWidget(fields["maxrad"], 10, 1)

    layout.addWidget(_lbl("Min radius km:"), 11, 0)
    fields["minrad"] = _entry("0")
    fields["minrad"].setToolTip(
        "Inner radius (km) \u2014 excludes stations closer than this,\n"
        "e.g. to skip clipped near-field channels.")
    layout.addWidget(fields["minrad"], 11, 1)

    # ── Time window ───────────────────────────────────────────────────────────
    _sep_row(12)

    layout.addWidget(_lbl("Pre-origin (s):"), 13, 0)
    fields["pre_origin"] = _entry("300", "seconds before origin")
    fields["pre_origin"].setToolTip(
        "Seconds of data requested before the origin time\n"
        "(pre-event noise for filtering and PSD comparison).")
    layout.addWidget(fields["pre_origin"], 13, 1)

    _t_origin_default = (
        str(UTCDateTime(float(_st.state["event_time"])))[:19]
        if _st.state["event_time"] is not None
        else datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).strftime("%Y-%m-%dT%H:%M:%S")
    )
    layout.addWidget(_lbl("* Origin UTC:"), 14, 0)
    fields["starttime"] = _entry(_t_origin_default, "YYYY-MM-DDTHH:MM:SS")
    fields["starttime"].setToolTip(
        "Reference (origin) time, UTC \u2014 required.  The request window is\n"
        "this time minus Pre-origin to this time plus Post-origin.")
    layout.addWidget(fields["starttime"], 14, 1)

    layout.addWidget(_lbl("Post-origin (s):"), 15, 0)
    fields["duration"] = _entry("1800")
    fields["duration"].setToolTip(
        "Seconds of data requested after the origin time.  Size for the\n"
        "slowest phase expected at the farthest station (infrasound at\n"
        "1000 km needs ~1 hour).")
    layout.addWidget(fields["duration"], 15, 1)

    layout.addWidget(_lbl("Max channels:"), 16, 0)
    fields["maxsta"] = _entry("100", "safety cap on bulk request size")
    fields["maxsta"].setToolTip(
        "Safety cap: at most this many channels are downloaded even if\n"
        "more are checked in the selection window (closest kept first).")
    layout.addWidget(fields["maxsta"], 16, 1)

    # ── Options ───────────────────────────────────────────────────────────────
    _sep_row(17)
    append_cb = QCheckBox("Append to existing data  (uncheck to replace)")
    append_cb.setChecked(True)
    append_cb.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')};")
    append_cb.setFont(mono)
    append_cb.setToolTip(
        "Checked: merge the download with the traces already loaded.\n"
        "Unchecked: replace the current session data.")
    layout.addWidget(append_cb, 18, 0, 1, 2)

    # Which stations: all, only those already loaded (e.g. add the
    # horizontals to loaded verticals), or only new ones (no duplicates).
    # Matched by NET.STA — channels/locations are the Channel field's job.
    layout.addWidget(_lbl("Stations:"), 19, 0)
    sta_scope = QComboBox()
    sta_scope.addItem("All Stations", "all")
    sta_scope.addItem("Loaded Stations", "loaded")
    sta_scope.addItem("Unloaded Stations", "new")
    sta_scope.setStyleSheet(dc_box.styleSheet())
    sta_scope.setFont(mono)
    sta_scope.setToolTip(
        "All Stations: every station the search finds.\n"
        "Loaded Stations: only stations you have loaded now — e.g. set\n"
        "Channel to HH1,HH2 (or BHN,BHE) to add the horizontals to the\n"
        "verticals you already have.\n"
        "Unloaded Stations: skip stations you already have, so nothing\n"
        "is pulled twice.  Matched by network + station.")
    layout.addWidget(sta_scope, 19, 1)

    # ── Status / error ────────────────────────────────────────────────────────
    err_lbl = QLabel("")
    err_lbl.setStyleSheet(
        f"color:{theme.get('FG_ERROR')}; background:{theme.get('BG_PANEL')};")
    err_lbl.setFont(QFont("Arial", 12))
    err_lbl.setWordWrap(True)
    layout.addWidget(err_lbl, 20, 0, 1, 2)

    _busy = [False]   # inventory fetch in flight (ignore extra clicks)
    _action_btns = []  # Download / Cancel — locked while a worker runs

    def _set_busy(on):
        _busy[0] = bool(on)
        for _b in _action_btns:
            _b.setEnabled(not on)

    # ── Phase 1: parse form, fetch inventory only (no waveforms) ─────────────
    def do_download():
        try:
            if _busy[0]:
                return
            datacenter = dc_box.currentData()
            network    = fields["network"].text().strip()   or "*"
            station    = fields["station"].text().strip()   or "*"
            channel    = fields["channel"].text().strip()   or "*"
            location   = fields["location"].text().strip()  or "*"
            lat_s      = fields["lat"].text().strip()
            lon_s      = fields["lon"].text().strip()
            pre_origin = float(fields["pre_origin"].text().strip() or "300")
            start_s    = fields["starttime"].text().strip()
            dur        = float(fields["duration"].text().strip() or "1800")
            maxchan    = max(1, int(fields["maxsta"].text().strip() or "100"))
            append     = append_cb.isChecked()
            scope      = sta_scope.currentData()
            # snapshot of the loaded stations (GUI thread) → worker filter
            _loaded = {(tr.stats.network or '', tr.stats.station)
                       for tr in _st.state.get("unique_traces") or []}
            _loaded_sta = {s_ for _n, s_ in _loaded}
            if scope == "loaded" and not _loaded:
                err_lbl.setText("No stations are loaded — choose "
                                "'All Stations'.")
                return
            if scope == "loaded" and station == "*":
                # ask the server for just these stations (faster)
                station = ",".join(sorted(_loaded_sta))

            def _is_loaded(net, sta):
                # a loaded trace without a network code (CSS) matches by name
                return (net, sta) in _loaded or ('', sta) in _loaded

            if not start_s:
                err_lbl.setText("Origin time is required.")
                return
            from .bulletin_dialog import WINDOW_MAX_S
            if pre_origin > WINDOW_MAX_S or dur > WINDOW_MAX_S:
                err_lbl.setText(f"Pre-origin and Post-origin are limited to "
                                f"{WINDOW_MAX_S} s (1 day) each.")
                return
            t_origin   = UTCDateTime(start_s)
            t0         = t_origin - pre_origin
            t1         = t_origin + dur

            spatial = {}
            if lat_s and lon_s:
                spatial["latitude"]   = float(lat_s)
                spatial["longitude"]  = float(lon_s)
                spatial["maxradius"]  = float(fields["maxrad"].text() or "500") / 111.195
                _minr = float(fields["minrad"].text() or "0") / 111.195
                if _minr > 0:
                    spatial["minradius"] = _minr

            # ── Origin-persistence notice ─────────────────────────────────────
            # If coordinates were given but an origin already exists, the
            # download will NOT change the origin (it persists once set).
            # Tell the user explicitly so the unchanged origin isn't a surprise.
            if lat_s and lon_s:
                _db = _st._db[0]
                _origin_set = (
                    _st.state.get("event_time") is not None
                    or bool(_db.get_origins())
                )
                if _origin_set:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.information(
                        dlg,
                        "Origin Unchanged",
                        "An origin is already set, so the coordinates entered "
                        "here are used only as a spatial search filter — the "
                        "session origin will <b>not</b> be changed.<br><br>"
                        "To change the origin, use Set Origin or the metadata "
                        "table.",
                        QMessageBox.StandardButton.Ok,
                    )

            # Distance-column reference point: the search center if given,
            # else the session origin (if set) — else distances show as "?".
            _clat = _clon = None
            if lat_s and lon_s:
                _clat, _clon = float(lat_s), float(lon_s)
            elif (_st.state["event_lat"] is not None
                  and _st.state["event_lon"] is not None):
                _clat = float(_st.state["event_lat"])
                _clon = float(_st.state["event_lon"])

            _set_busy(True)
            err_lbl.setText(f"Fetching channel list from {datacenter}…")

            def _inv_worker():
                def _emit(attr, *args):
                    """Re-fetch signals each call; silently drop if Qt object is gone."""
                    try:
                        sig = _sigs_ref()
                        if sig:
                            getattr(sig, attr).emit(*args)
                    except RuntimeError as e:
                        _dbg(2, f"dialogs.fdsn_dialog._inv_worker swallowed: {e}")

                try:
                    _emit("status", f"Connecting to {datacenter}…")
                    client = make_fdsn_client(datacenter)

                    _emit("status", "Fetching station inventory (with response)…")
                    try:
                        inv = client.get_stations(
                            network=network, station=station,
                            location=location, channel=channel,
                            starttime=t0, endtime=t1,
                            level="response", **spatial,
                        )
                    except Exception:
                        # Some data centers don't support level=response for
                        # all channels; fall back to channel-level metadata
                        inv = client.get_stations(
                            network=network, station=station,
                            location=location, channel=channel,
                            starttime=t0, endtime=t1,
                            level="channel", **spatial,
                        )

                    # Build availability rows for the selection window
                    rows = []
                    _seen = set()
                    for net_obj in inv:
                        for sta_obj in net_obj:
                            _dkm = -1.0
                            if _clat is not None:
                                _dkm = locations2degrees(
                                    _clat, _clon,
                                    sta_obj.latitude,
                                    sta_obj.longitude) * 111.19
                            for cha_obj in sta_obj:
                                key = (net_obj.code, sta_obj.code,
                                       cha_obj.location_code or '',
                                       cha_obj.code)
                                if key in _seen:
                                    continue   # duplicate channel epoch
                                _seen.add(key)
                                rows.append({
                                    'net': net_obj.code,
                                    'netname': net_obj.description or '',
                                    'sta': sta_obj.code,
                                    'loc': cha_obj.location_code or '',
                                    'chan': cha_obj.code,
                                    'dist_km': _dkm,
                                    'phases': [],
                                    'npick': 0,
                                    'srate': float(
                                        cha_obj.sample_rate or 0.0),
                                    'stla': sta_obj.latitude,
                                    'stlo': sta_obj.longitude,
                                })
                    if scope != "all":
                        _n0 = len(rows)
                        want = scope == "loaded"
                        rows = [r for r in rows
                                if _is_loaded(r['net'], r['sta']) == want]
                        print(f"  [FDSN] station scope '{scope}': "
                              f"{len(rows)} of {_n0} channel(s) kept")
                    rows.sort(key=lambda r: (
                        r['dist_km'] if r['dist_km'] >= 0 else 1e9,
                        r['sta'], r['chan'], r['loc']))

                    # Deliver to GUI thread → channel-selection window
                    _emit("psd_done", {"_fdsn_avail": {
                        "inv": inv, "rows": rows,
                        "datacenter": datacenter,
                        "t_origin": t_origin,
                        "pre_origin": pre_origin, "dur": dur,
                        "maxchan": maxchan, "append": append,
                        "lat_s": lat_s, "lon_s": lon_s,
                    }})

                except Exception as exc:
                    _emit("psd_done", {"_fdsn_avail": {"error": str(exc)}})

            threading.Thread(target=_inv_worker, daemon=True).start()

        except Exception as exc:
            _set_busy(False)
            err_lbl.setText(f"Error: {exc}")

    # ── Phase 2 (GUI thread): channel-selection window, then download ────────
    def _on_avail(payload):
        if not isinstance(payload, dict) or "_fdsn_avail" not in payload:
            return
        _set_busy(False)
        data = payload["_fdsn_avail"]
        if "error" in data:
            err_lbl.setText(f"Inventory error: {data['error']}")
            return
        rows = data["rows"]
        if not rows:
            err_lbl.setText("No stations matched the search criteria.")
            return
        err_lbl.setText("")

        # Same selection window the bulletin downloader uses.  npick_default=0
        # because a plain FDSN search carries no pick counts (Picks ≥ 3 would
        # hide every row).
        from .bulletin_dialog import _availability_dialog
        orig = {
            'lat': (float(data['lat_s']) if data['lat_s']
                    else (_st.state["event_lat"] or 0.0)),
            'lon': (float(data['lon_s']) if data['lon_s']
                    else (_st.state["event_lon"] or 0.0)),
            'time': float(data['t_origin']),
            'mb': -999.0,
        }
        sel = _availability_dialog(
            dlg, 0, orig, rows,
            data['pre_origin'] / 60.0, data['dur'] / 60.0,
            npick_default=0, label=f"FDSN {data['datacenter']}")
        if sel is None:
            err_lbl.setText("Download cancelled.")
            return
        chans, pre_min, post_min = sel
        if not chans:
            return
        maxchan = data['maxchan']
        if len(chans) > maxchan:
            print(f"  FDSN: {len(chans)} channel(s) checked — capping at "
                  f"Max channels = {maxchan}")
            chans = chans[:maxchan]

        t0 = data['t_origin'] - pre_min * 60.0
        t1 = data['t_origin'] + post_min * 60.0
        total_dur = (pre_min + post_min) * 60.0

        # ── Volume warning from the ACTUAL selected channels + rates ─────────
        # 4 bytes per sample (float32 MiniSEED encoding); channels with an
        # unknown rate assume 100 sps.
        _rate = {(r['net'], r['sta'], r['loc'], r['chan']): r['srate']
                 for r in rows}
        _est_mb = sum((_rate.get(c[:4]) or 100.0) * total_dur * 4
                      for c in chans) / 1e6
        if _est_mb > 80:
            from PySide6.QtWidgets import QMessageBox
            reply = QMessageBox.question(
                dlg,
                "Large Request",
                f"Estimated download size is <b>~{_est_mb:.0f} MB</b> "
                f"({len(chans)} channels × {total_dur:.0f} s).<br><br>"
                "Requests over ~80 MB may be throttled or rejected by the "
                "server.<br><br>Proceed anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        dlg.accept()
        _start_download(data, chans, t0, t1)

    # ── Phase 3: background download of exactly the selected channels ────────
    def _start_download(data, chans, t0, t1):
        inv        = data["inv"]
        datacenter = data["datacenter"]
        t_origin   = data["t_origin"]
        append     = data["append"]
        lat_s      = data["lat_s"]
        lon_s      = data["lon_s"]

        # Prune the search inventory down to ONLY the selected channels so
        # unselected stations never enter the session inventory (and thus
        # never get written to responses/*.xml on project save).
        _sel = {(n, s, l, c) for n, s, l, c, _d in chans}
        _kept_nets = []
        for _net in inv:
            _kept_stas = []
            for _sta in _net:
                _kept_chas = [
                    _cha for _cha in _sta
                    if (_net.code, _sta.code,
                        _cha.location_code, _cha.code) in _sel]
                if _kept_chas:
                    _sta = _sta.copy()
                    _sta.channels = _kept_chas
                    _kept_stas.append(_sta)
            if _kept_stas:
                _net = _net.copy()
                _net.stations = _kept_stas
                _kept_nets.append(_net)
        inv = inv.copy()
        inv.networks = _kept_nets
        if DEBUG:
            print(f"  [FDSN] inventory pruned to {len(_sel)} selected "
                  f"channel(s): {sorted({s for _n, s, _l, _c in _sel})}")

        def _worker():
            def _emit(attr, *args):
                """Re-fetch signals each call; silently drop if Qt object is gone."""
                try:
                    sig = _sigs_ref()
                    if sig:
                        getattr(sig, attr).emit(*args)
                except RuntimeError as e:
                    _dbg(2, f"dialogs.fdsn_dialog._emit swallowed: {e}")

            try:
                client = make_fdsn_client(datacenter)

                bulk = [(net, sta, loc, chan, t0, t1)
                        for net, sta, loc, chan, _d in chans]
                _emit("status", f"Downloading {len(bulk)} channel(s) from {datacenter}…")

                from ..datasources.fdsn_client import (
                    is_download_limit, DOWNLOAD_LIMIT_SHORT)
                try:
                    st = client.get_waveforms_bulk(bulk)
                except Exception as _be:
                    if is_download_limit(_be):
                        # HTTP 429: blocked until the hour / midnight UTC —
                        # hundreds of single requests would only be refused
                        print(f"  [FDSN] download limit: {_be}")
                        _emit("err", DOWNLOAD_LIMIT_SHORT)
                        return
                    _dbg(1, f"[FDSN] bulk request failed ({_be}) — "
                            f"falling back to single requests")
                    st = None
                if not st:
                    # Some datacenters (RASPISHAKE) don't support POST bulk
                    # requests or wildcards and answer 204 for data they DO
                    # serve — retry channel-by-channel with plain GETs.
                    _emit("status", f"Bulk request empty — retrying "
                                    f"{len(bulk)} channel(s) individually…")
                    st = Stream()
                    for _i, (_bn, _bs, _bl, _bc, _bt0, _bt1) in enumerate(bulk):
                        try:
                            st += client.get_waveforms(_bn, _bs, _bl, _bc,
                                                       _bt0, _bt1)
                        except Exception as _se:
                            if is_download_limit(_se):
                                print(f"  [FDSN] download limit: {_se}")
                                _emit("err", DOWNLOAD_LIMIT_SHORT)
                                return
                            _dbg(2, f"[FDSN] {_bn}.{_bs}.{_bl}.{_bc}: {_se}")
                        if (_i + 1) % 5 == 0:
                            _emit("status",
                                  f"Single-channel retry {_i + 1}/{len(bulk)}"
                                  f"  ·  {len(st)} trace(s) so far…")
                if not st:
                    _msg = "Server returned no waveform data."
                    if datacenter != "EIDA":
                        # station lists are shared between data centers,
                        # waveforms are not — EarthScope lists European
                        # stations whose data only EIDA nodes serve
                        _msg += ("  The station list can come from a data "
                                 "center that does not hold the waveforms — "
                                 "for European networks choose EIDA.")
                    _emit("err", _msg)
                    return

                # One recording split by the server (00:00 UTC cut, records
                # overlapping a few s) → one trace: identical overlaps
                # dropped, ≤ STITCH_MAX_GAP-sample gaps filled; real gaps
                # and conflicting overlaps stay split (dsp.stitch_segments)
                from ..dsp import stitch_segments
                _n_seg = len(st)
                _joined, _notes = stitch_segments(st)
                st = Stream(_joined)
                for _nt in _notes:
                    print(f"  [FDSN] stitch: {_nt}")
                if _n_seg != len(st):
                    print(f"  [FDSN] stitch: {_n_seg} segment(s) → {len(st)} trace(s)")

                # Stamp SAC coords from inventory onto each trace
                for tr in st:
                    try:
                        coords = inv.get_coordinates(tr.id, t0)
                        if not hasattr(tr.stats, "sac"):
                            tr.stats.sac = {}
                        tr.stats.sac["stla"] = coords["latitude"]
                        tr.stats.sac["stlo"] = coords["longitude"]
                        tr.stats.sac["stel"] = coords.get("elevation", 0.0)
                    except Exception as e:
                        _dbg(2, f"dialogs.fdsn_dialog._worker swallowed: {e}")
                    # channel orientation → sitechan hang/vang (3C tools)
                    try:
                        o_ = inv.get_orientation(tr.id, t0)
                        if o_.get("azimuth") is not None:
                            tr.stats.sac["cmpaz"] = float(o_["azimuth"])
                        if o_.get("dip") is not None:
                            # SEED dip −90 = up; SAC cmpinc 0 = up
                            tr.stats.sac["cmpinc"] = float(o_["dip"]) + 90.0
                    except Exception as e:
                        _dbg(2, f"dialogs.fdsn_dialog orientation: {e}")

                # Build unique traces from ONLY the new download.
                # _finish_load(append) merges with existing traces.
                unique = build_unique_traces(st)
                # Channels the server listed but returned no data for (e.g.
                # Raspberry Shakes that are registered but offline) — say so,
                # otherwise a 1-of-5 download looks like a GWV failure
                _got = {tr.id for tr in st}
                _none = [f"{b[0]}.{b[1]}.{b[2]}.{b[3]}" for b in bulk
                         if f"{b[0]}.{b[1]}.{b[2]}.{b[3]}" not in _got]
                _msg = (f"Downloaded {len(st)} trace(s)  ·  "
                        f"{len(unique)} new channel(s).")
                if _none:
                    _msg += (f"  {len(_none)} of {len(bulk)} channel(s) had no "
                             f"data on the server: " + ", ".join(_none[:6])
                             + (" …" if len(_none) > 6 else ""))
                    print(f"  [FDSN] no data on server for: {', '.join(_none)}")
                    if datacenter != "EIDA" and len(_none) * 2 >= len(bulk):
                        _msg += ("  (Missing European networks? Their "
                                 "waveforms are at EIDA — choose EIDA.)")
                _emit("status", _msg)

                # Import station metadata into DB from SAC headers.
                sac_meta = _extract_sac_metadata(st)
                db = _st._db[0]
                try:
                    if sac_meta['site']:
                        db.import_site(sac_meta['site'],
                                       insert_only=True)
                    if sac_meta['sitechan']:
                        db.import_sitechan(sac_meta['sitechan'],
                                           insert_only=True)
                except Exception as _e:
                    print(f"  FDSN SAC metadata import: {_e}")

                # Set origin from FDSN search coordinates only if no origin
                # is already established — origin persists once set and may
                # only be changed via Set Origin or the metadata table.
                if lat_s and lon_s:
                    _origin_set = (
                        _st.state.get("event_time") is not None
                        or bool(db.get_origins())
                    )
                    if not _origin_set:
                        # set_event emits origin_changed (queued to the GUI
                        # thread — this runs on the download worker).
                        from ..actions import set_event
                        set_event(float(lat_s), float(lon_s), t_origin)
                        _maybe_add_origin_to_db()

                # Write each unique trace to its own SAC file.
                # SAC is one file per trace — no mixed encodings or record
                # lengths.  Each trace gets its own _file_path so
                # ensure_cached can re-read the exact raw counts for that
                # trace without interference from other traces.
                _cache_dir = os.path.join(
                    os.path.expanduser("~"), ".cache", "gwv", "fdsn")
                os.makedirs(_cache_dir, exist_ok=True)
                _safe = datacenter.replace("/", "_")
                _ts   = str(t0).replace(":", "").replace(".", "")[:15]
                # Write every downloaded trace to a SAC cache file.
                # Since unique now only contains new traces (not existing),
                # every trace needs a cache file for project save to work.
                _sac_files = []
                for _tr in unique:
                    # Full NET.STA.LOC.CHAN — without net/loc, two locations
                    # (IU.COLA.00/.10) or same-named stations in different
                    # networks shared one file and overwrote each other.
                    # Plus the SEGMENT start: a server returns one channel in
                    # several segments (EarthScope splits at midnight UTC);
                    # under one name the last overwrote the others, and every
                    # segment then re-read that file — 18.7 h of a 24 h
                    # download vanished, the rest drawn at the wrong time.
                    _seg = _tr.stats.starttime.strftime('%Y%m%dT%H%M%S%f')[:-3]
                    _sac = os.path.join(
                        _cache_dir,
                        f"{_safe}_{_ts}_{_tr.stats.network}_{_tr.stats.station}_"
                        f"{_tr.stats.location}_{_tr.stats.channel}_{_seg}.sac")
                    try:
                        _tr.write(_sac, format="SAC")
                        _tr._file_path = _sac
                        _sac_files.append(_sac)
                    except Exception as _e:
                        print(f"  FDSN SAC cache write failed {_tr.stats.station}: {_e}")
                if _sac_files:
                    _st._loaded_source_files[:] = _sac_files
                    print(f"  FDSN cache: wrote {len(_sac_files)} SAC file(s) → {_cache_dir}")

                # Merge inventory into state NOW (still in worker thread) so
                # the cache worker spawned by _finish_load already sees the
                # full merged inventory.  Without this there is a race where
                # the cache worker calls process_trace before _on_inv_loaded
                # runs on the GUI thread, and I51H3's response lookup fails
                # because the new inventory only contains I51H4.
                _before_merge = [f"{n.code}.{s.code}" for n in (_st._inventory[0] or []) for s in n]
                _new_inv_stas = [f"{n.code}.{s.code}" for n in inv for s in n]
                if _st._inventory[0] is not None:
                    try:
                        from ..dsp import merge_inventory as _mi
                        _st._inventory[0] = _mi(_st._inventory[0], inv)
                    except Exception:
                        _st._inventory[0] = inv
                else:
                    _st._inventory[0] = inv
                _after_merge = [f"{n.code}.{s.code}" for n in (_st._inventory[0] or []) for s in n]
                if DEBUG:
                    print(f"\n  [FDSN] pre-emit inv merge: before={_before_merge} new={_new_inv_stas} after={_after_merge}")

                _lm = 'append' if append and _st.state.get('unique_traces') else 'fresh'
                if DEBUG:
                    print(f"  [FDSN] emitting loaded with load_mode={_lm} unique_stas={[t.stats.station for t in unique]}")
                _st.state['load_mode'] = _lm
                _emit("loaded", unique)
                _emit("inv_loaded", inv)   # inventory available for response tools

            except Exception as exc:
                _emit("err", f"Download error: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    # Availability payload arrives on the bus from the inventory worker;
    # auto-disconnects when this dialog closes.
    _sg = _sigs_ref()
    if _sg is not None:
        connect_until_closed(dlg, _sg.psd_done, _on_avail)

    # ── Buttons ───────────────────────────────────────────────────────────────
    btn_row = QWidget()
    btn_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bl = QHBoxLayout(btn_row)
    bl.setContentsMargins(0, 4, 0, 0)
    bl.setSpacing(8)
    for txt, fn, bg in [
        ("Download",  do_download, theme.get("SUCCESS")),
        ("Cancel",    dlg.reject,  theme.get("BG_INPUT")),
    ]:
        b = QPushButton(txt)
        b.setStyleSheet(
            f"background:{bg}; color:{theme.fg_for(bg)}; "
            f"border:none; padding:4px 12px;")
        b.setFont(mono)
        b.clicked.connect(fn)
        _action_btns.append(b)
        bl.addWidget(b)
    bl.addStretch()
    layout.addWidget(btn_row, 21, 0, 1, 2)

    # Apply pre-fill values from bulletin import (if provided)
    if prefill_station:
        fields["station"].setText(prefill_station)
    if prefill_start:
        fields["starttime"].setText(prefill_start)
        fields["pre_origin"].setText("0")   # bulletin already computed window
    if prefill_end:
        try:
            from obspy import UTCDateTime as _UTC
            _dur = float(_UTC(prefill_end)) - float(_UTC(
                prefill_start or fields["starttime"].text()))
            fields["duration"].setText(str(max(60, int(_dur))))
        except Exception:
            pass

    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
