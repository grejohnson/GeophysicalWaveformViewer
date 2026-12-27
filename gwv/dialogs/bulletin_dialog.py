# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/bulletin_dialog.py — ISC/IDC Bulletin Import dialog.

Query the ISC web service for reviewed seismic events, browse results,
and import selected events (origins + arrivals + magnitudes + associations)
into the project database.
"""
import threading
import time as _time
from datetime import datetime, timedelta, timezone

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtCore import Qt, QTimer

from .. import state as _st
from .. import theme
from ..signals import _sigs_ref


# ── Channel availability selection ──────────────────────────────────────────

_FAST_BANDS = set("BHSEMCDFG")      # band codes with usable sample rates
_SEIS_INSTR = set("HLN")            # seismometer / low-gain / accelerometer

# Instrument-code tiers for the availability dialog's Types filter.
# SEED instrument code D (pressure) splits by ORIENTATION code:
#   F = infrasound, H = hydrophone, O/I = barometric outside/inside.
# So BDF is infrasound but BDO is a weather channel.
_TYPE_SEIS = set("HLNP")            # seismometer/low-gain/accel + geophone P
_WX_INSTR = set("WKIR")             # wind / temperature / humidity / rain


def _is_weather(chan: str) -> bool:
    c = (chan or '').upper()
    if len(c) < 2:
        return False
    if c[1] in _WX_INSTR:
        return True
    return c[1] == 'D' and len(c) > 2 and c[2] in 'OI'


def _is_hydro(chan: str) -> bool:
    # Hydrophone: pressure instrument, sensor type H (BDH/EDH/HDH).
    c = (chan or '').upper()
    return len(c) > 2 and c[1] == 'D' and c[2] == 'H'


def _is_infra(chan: str) -> bool:
    # Pressure channels that are not barometric and not hydrophone
    # (BDF infrasound, plus any unrecognized D sensor type).
    c = (chan or '').upper()
    return (len(c) > 1 and c[1] == 'D'
            and not _is_weather(c) and not _is_hydro(c))


def _is_seis(chan: str) -> bool:
    c = (chan or '').upper()
    return len(c) > 1 and c[1] in _TYPE_SEIS


# Combo index → channel-code predicate (None = everything)
_TYPE_TIERS = (lambda c: _is_seis(c) or _is_infra(c),
               _is_seis, _is_infra, _is_hydro, _is_weather, None)



def _default_checked(chan: str) -> bool:
    """Pre-check rule for the availability dialog.

    Seismic channels (instrument H/L/N): fast-band verticals only.
    Non-seismic (pressure, etc.): everything on a fast band, except
    weather channels (barometric ?DO/?DI, wind/temp/humidity/rain).
    Long/very-long-period bands (L, V, U, R, ...) are never pre-checked.
    """
    c = (chan or '').strip().upper()
    if len(c) < 2 or c[0] not in _FAST_BANDS:
        return False
    if _is_weather(c):
        return False
    if c[1] in _SEIS_INSTR:
        return len(c) >= 3 and c[2] == 'Z'
    return True


def _default_selection(rows, npick_min, rate_min=0.0):
    """Row indices checked by default.

    Per (net, sta, component) group of default-eligible channels, keep
    exactly one: instrument-H (high-gain seismometer, the monitoring
    channel) beats other instruments regardless of rate, then the highest
    sample rate wins (BHZ+HHZ → HHZ; BHZ beats a faster HNZ accelerometer).
    rate_min > 0 excludes slow channels (e.g. 1 Hz LHZ) from defaults.
    """
    groups = {}
    for i, row in enumerate(rows):
        if not _default_checked(row['chan']):
            continue
        if row.get('npick', 0) < npick_min:
            continue
        if rate_min > 0 and row.get('srate', 0) < rate_min:
            continue
        c = row['chan'].upper()
        comp = c[2] if len(c) > 2 else ''
        # Pressure channels: the third code is the sensor type, not an
        # orientation — group per station so one channel per phenomenology
        # is checked: hydrophones (?DH) separately from infrasound (?DF).
        # (Barometric ?DO/?DI is excluded upstream by _default_checked.)
        if c[1] == 'D':
            comp = 'DH' if _is_hydro(c) else 'D'
        groups.setdefault((row['net'], row['sta'], comp), []).append(i)

    sel = set()
    for idxs in groups.values():
        def _rank(i):
            c = rows[i]['chan'].upper()
            is_h = len(c) > 1 and c[1] == 'H'
            # Pressure sensor preference: infrasound > overpressure > rest
            pref = ({'F': 2, 'B': 1}.get(c[2] if len(c) > 2 else '', 0)
                    if c[1] == 'D' else 0)
            # Tiebreak equal rates by band: broadband beats short-period
            # (BHZ over SHZ at 40 sps, HHZ over EHZ at 100 sps).
            is_bb = c[0] in "FCHBM"
            return (pref, 1 if is_h else 0, rows[i]['srate'],
                    1 if is_bb else 0)
        sel.add(max(idxs, key=_rank))
    return sel


# Sentinel returned by _availability_dialog when the user cancels the
# whole queue (this event AND every remaining one), not just this event.
CANCEL_ALL = object()


_MUSTANG_URL = "https://service.iris.edu/mustang/measurements/1/query"
_MUSTANG_MAX_DAYS = 400   # skip the pass for absurdly spread catalogs


def _mustang_avail_pcts(events, status=None):
    """Actual-waveform availability across a multi-event import.

    events: [(rows, t0, t1)] — one entry per event, rows as built by the
    phase-1 worker, t0/t1 the event's request window (UTCDateTime).

    Queries MUSTANG percent_availability once per unique UTC day touched
    by any event window (stations/channels comma-batched), then scores
    each (net, sta, loc, chan) as the mean over ALL events of its daily
    availability on that event's day(s).  A channel with no measurement
    on an event's day scores 0 for that event — so 100 means data truly
    exists for every event.  Daily granularity: EarthScope retired the
    fdsnws-availability service, MUSTANG is the finest remaining source.

    Returns {key: pct} or None when the service is unavailable (caller
    falls back to metadata-epoch coverage).
    """
    import requests
    from datetime import timedelta

    n_ev = len(events)
    if n_ev < 2:
        return None

    # Per event: the UTC day strings its window touches; day → union of
    # channel keys we need measured that day.
    ev_days = []
    day_keys = {}
    for rows, t0, t1 in events:
        days = []
        d = t0.datetime.date()
        d_end = t1.datetime.date()
        while d <= d_end:
            days.append(str(d))
            d += timedelta(days=1)
        ev_days.append(days)
        keys = {(r['net'], r['sta'], r['loc'], r['chan']) for r in rows}
        for day in days:
            day_keys.setdefault(day, set()).update(keys)

    if not day_keys or len(day_keys) > _MUSTANG_MAX_DAYS:
        if len(day_keys) > _MUSTANG_MAX_DAYS:
            print(f"  MUSTANG availability: {len(day_keys)} day(s) — too "
                  f"many, falling back to metadata epochs")
        return None

    # day → {key: daily pct}
    meas = {}
    n_fail = 0
    _days_sorted = sorted(day_keys)
    for di, day in enumerate(_days_sorted):
        keys = day_keys[day]
        if not keys:
            continue
        if status:
            status(f"MUSTANG waveform availability: day "
                   f"{di + 1}/{len(_days_sorted)}…")
        nets = sorted({k[0] for k in keys})
        stas = sorted({k[1] for k in keys})
        chas = sorted({k[3] for k in keys})
        day_map = meas.setdefault(day, {})
        _SCHUNK = 150
        for ci in range(0, len(stas), _SCHUNK):
            try:
                r = requests.get(_MUSTANG_URL, params=dict(
                    metric="percent_availability",
                    net=",".join(nets),
                    sta=",".join(stas[ci:ci + _SCHUNK]),
                    loc="*", cha=",".join(chas), format="text",
                    timewindow=f"{day}T00:00:00,{day}T23:59:59"),
                    timeout=30)
                if r.status_code != 200:
                    # 404 = no measurements for these targets that day —
                    # a real answer (0%), not a failure.
                    if r.status_code != 404:
                        n_fail += 1
                    continue
            except Exception as exc:
                print(f"  MUSTANG {day}: {exc}")
                n_fail += 1
                continue
            for line in r.text.splitlines():
                if not line.startswith('"') or line.startswith('"value"') \
                        or line.startswith('"Percent'):
                    continue
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) < 2:
                    continue
                tgt = parts[1].split('.')
                if len(tgt) != 5:
                    continue
                key = (tgt[0], tgt[1], tgt[2], tgt[3])
                try:
                    val = float(parts[0].lstrip('"'))
                except ValueError:
                    continue
                # Multiple quality codes for one channel: keep the max
                if val > day_map.get(key, -1.0):
                    day_map[key] = val
        # Early bail: if nothing has come back and everything failed,
        # the service is down — let the caller fall back.
        if di == 2 and n_fail and not any(meas.values()):
            print("  MUSTANG availability: service unreachable — "
                  "falling back to metadata epochs")
            return None

    # Score: per event, a channel's availability is the mean over the
    # event's day(s) (missing day = 0); pct = mean over all events.
    totals = {}
    for (rows, _t0, _t1), days in zip(events, ev_days):
        for r in rows:
            key = (r['net'], r['sta'], r['loc'], r['chan'])
            v = sum(meas.get(d, {}).get(key, 0.0) for d in days) / len(days)
            totals[key] = totals.get(key, 0.0) + v
    return {k: v / n_ev for k, v in totals.items()}


# Waveform requests the server refuses because it is busy or down (503,
# 504, time-outs) are retried after these waits; EarthScope's 503 carries
# "retry-after: 30", but ObsPy does not expose response headers, so the
# first wait uses that value and later ones back off.  A chunk still
# failing after the last retry marks the server DOWN: the remaining chunks
# are not requested, the bulletin is kept and the user is told plainly.
_RETRY_WAITS = (30.0, 60.0)


def _server_unavailable(exc):
    """Short reason if *exc* means the data center is busy / down (retry
    later), else None (a real request error: bad channel, no data, …)."""
    m = str(exc)
    if "503" in m or "Service temporarily unavailable" in m or \
            "too many requests" in m.lower():
        return "503 Service Unavailable — too many requests"
    if "504" in m or "Gateway Timeout" in m:
        return "504 Gateway Timeout"
    if "502" in m or "Bad Gateway" in m:
        return "502 Bad Gateway"
    if "timed out" in m.lower() or "Timed Out" in m:
        return "request timed out"
    if "Connection" in m and ("refused" in m or "reset" in m or "aborted" in m):
        return "connection failed"
    return None


# Download window cap, each side of the origin: 1 day.  Spin boxes are
# sized from their widest text — a fixed width once hid the 4th digit, so
# it looked as if nothing above 999 could be typed.
WINDOW_MAX_S = 86400


def _fit_spin_width(sp, widest):
    """Width that shows *widest* (prefix + digits + suffix) plus the spin
    buttons."""
    sp.setFixedWidth(sp.fontMetrics().horizontalAdvance(widest) + 34)


def _availability_dialog(parent, orid, orig, rows, pre_default, post_default,
                         npick_default=0, label=None, download=True,
                         remaining=0):
    """Modal per-event channel-selection dialog.

    rows: [{'net','sta','loc','chan','dist_km','phases','npick','srate'}, ...]
    npick_default: initial value of the Picks ≥ spinner (use 0 when the
                   rows carry no pick counts, e.g. a plain FDSN search).
    label: header/title identifier; defaults to "ORID:{orid}".
    download: False = Bulletin Only mode — the selection gates which
              stations' arrivals are kept, no waveforms are fetched.
    remaining: number of events still queued after this one.  When > 0 an
               "Apply to all remaining" checkbox is shown and the return
               grows a 4th element (bool).
    Returns ([(net, sta, loc, chan, dist_km), ...], pre_min, post_min)
    — plus apply_all bool when remaining > 0 — or None if the user
    cancelled this event, or the CANCEL_ALL sentinel if the user
    cancelled the entire remaining queue.
    """
    o_time = float(orig.get('time', 0))
    mb = orig.get('mb', -999.0)
    mag_s = f"M{mb:.1f}" if mb and mb != -999.0 else ""
    t_str = ""
    try:
        from obspy import UTCDateTime as _UTC
        t_str = str(_UTC(o_time))[:19]
    except Exception:
        pass

    _ident = label if label else f"ORID:{orid}"

    # Parenting depends on how the CALLER is shown:
    #  - Bulletin dialog (non-modal show()): parent the cart to the MAIN
    #    window.  WindowModal blocks the parent's siblings too, and the
    #    map dialog is a sibling of the bulletin dialog — parenting there
    #    froze the map.  The bulletin dialog is disabled/raised manually.
    #  - FDSN dialog (app-modal exec()): the cart MUST be a child of the
    #    modal caller or the caller's app-modality locks the cart out.
    _caller_modal = parent is not None and parent.isModal()
    dlg = QDialog(parent if _caller_modal else _st.main_window[0])
    dlg.setWindowTitle(f"Channel Availability — {_ident}")
    dlg.resize(860, 540)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    mono = QFont("Arial", 12)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(8, 8, 8, 8)
    lay.setSpacing(5)

    hdr = QLabel(
        f"{_ident}  {orig.get('lat', 0):.2f}°  {orig.get('lon', 0):.2f}°  "
        f"{mag_s}  {t_str}")
    hdr.setFont(mono)
    hdr.setStyleSheet(f"color:{theme.get('FG_TEXT')};")
    lay.addWidget(hdr)

    count_lbl = QLabel("")
    count_lbl.setFont(mono)
    count_lbl.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    lay.addWidget(count_lbl)

    # ── Filter bar ────────────────────────────────────────────────────────
    _in_bg = theme.get('BG_INPUT')
    _in_fg = theme.fg_for(_in_bg)
    _combo_css = (
        f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{_in_bg}; "
        f"color:{_in_fg}; selection-background-color:{theme.get('ACCENT')}; }}")

    filt_row = QWidget()
    fr = QHBoxLayout(filt_row)
    fr.setContentsMargins(0, 0, 0, 0)
    fr.setSpacing(6)

    def _flbl(text):
        l = QLabel(text)
        l.setFont(mono)
        l.setStyleSheet(f"color:{theme.get('FG_DIM')};")
        return l

    def _fcombo(values):
        cb = QComboBox()
        cb.setFont(mono)
        cb.setStyleSheet(_combo_css)
        cb.addItem("All")
        cb.addItems(values)
        return cb

    fr.addWidget(_flbl("Types:"))
    type_cb = QComboBox()
    type_cb.setFont(mono)
    type_cb.setStyleSheet(_combo_css)
    type_cb.addItems(["Seis + Infra", "Seis", "Infra", "Hydro", "Weather",
                      "All"])
    type_cb.setCurrentText("All")
    type_cb.setToolTip(
        "Instrument-type tier:\n"
        "Seis + Infra — seismometers, accelerometers, geophones, infrasound\n"
        "Seis — seismometers, accelerometers, geophones only\n"
        "Infra — infrasound (?DF) only\n"
        "Hydro — hydrophones (?DH) only\n"
        "Weather — barometric (?DO/?DI), wind, temperature, humidity, rain\n"
        "All — everything, including state-of-health channels")
    fr.addWidget(type_cb)

    fr.addWidget(_flbl("Net:"))
    net_cb = _fcombo(sorted(set(x['net'] for x in rows)))
    fr.addWidget(net_cb)

    fr.addWidget(_flbl("Chan:"))
    chan_cb = _fcombo(sorted(set(x['chan'] for x in rows)))
    fr.addWidget(chan_cb)

    fr.addWidget(_flbl("Phase:"))
    _all_ph = sorted(set(p for x in rows for p in x['phases']))
    phase_cb = _fcombo(_all_ph)
    phase_cb.setToolTip("Show only stations with this picked phase")
    fr.addWidget(phase_cb)

    _fspin_css = (f"background:{_in_bg}; color:{_in_fg}; border:none;")
    fr.addWidget(_flbl("Picks \u2265"))
    npick_spin = QDoubleSpinBox()
    npick_spin.setRange(0, 99)
    npick_spin.setValue(npick_default)
    npick_spin.setDecimals(0)
    npick_spin.setSingleStep(1)
    npick_spin.setFont(mono)
    npick_spin.setFixedWidth(55)
    npick_spin.setStyleSheet(_fspin_css)
    npick_spin.setToolTip(
        "Hide stations with fewer picks than this — also used by the\n"
        "Defaults button when clicked")
    fr.addWidget(npick_spin)

    chk_only = QCheckBox("Show checked only")
    chk_only.setFont(mono)
    chk_only.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    chk_only.setToolTip(
        "Review exactly what will download — hides every unchecked row\n"
        "(on top of the other filters)")
    fr.addWidget(chk_only)

    fr.addStretch()
    lay.addWidget(filt_row)

    # Second row: live substring search boxes (kept separate — the top row
    # was getting crowded)
    search_row = QWidget()
    sr = QHBoxLayout(search_row)
    sr.setContentsMargins(0, 0, 0, 0)
    sr.setSpacing(6)
    _edit_css = (
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:2px 5px;")

    sr.addWidget(_flbl("Search  Net:"))
    net_e = QLineEdit()
    net_e.setFont(mono)
    net_e.setFixedWidth(70)
    net_e.setStyleSheet(_edit_css)
    net_e.setToolTip("Substring match on network code")
    sr.addWidget(net_e)

    sr.addWidget(_flbl("Sta:"))
    sta_e = QLineEdit()
    sta_e.setFont(mono)
    sta_e.setFixedWidth(90)
    sta_e.setStyleSheet(_edit_css)
    sta_e.setToolTip("Substring match on station code")
    sr.addWidget(sta_e)

    sr.addWidget(_flbl("Chan:"))
    chan_e = QLineEdit()
    chan_e.setFont(mono)
    chan_e.setFixedWidth(90)
    chan_e.setStyleSheet(_edit_css)
    chan_e.setToolTip("Substring match on channel code (e.g. DF, HZ, BH)")
    sr.addWidget(chan_e)

    def _dspin(tooltip):
        sp = QDoubleSpinBox()
        sp.setRange(0, 50000)
        sp.setValue(0)
        sp.setDecimals(0)
        sp.setSingleStep(100)
        sp.setSuffix(" km")
        sp.setSpecialValueText("off")
        sp.setFont(mono)
        sp.setFixedWidth(95)
        sp.setStyleSheet(_fspin_css)
        sp.setToolTip(tooltip)
        return sp

    sr.addWidget(_flbl("Dist \u2265"))
    dist_min_spin = _dspin("Hide stations closer than this (0 = no limit)")
    sr.addWidget(dist_min_spin)

    sr.addWidget(_flbl("\u2264"))
    dist_max_spin = _dspin("Hide stations farther than this (0 = no limit)")
    sr.addWidget(dist_max_spin)

    def _rspin(tooltip):
        sp = QDoubleSpinBox()
        sp.setRange(0, 10000)
        sp.setValue(0)
        sp.setDecimals(1)
        sp.setSingleStep(10)
        sp.setSuffix(" Hz")
        sp.setSpecialValueText("off")
        sp.setFont(mono)
        sp.setFixedWidth(95)
        sp.setStyleSheet(_fspin_css)
        sp.setToolTip(tooltip)
        return sp

    sr.addWidget(_flbl("Rate \u2265"))
    rate_min_spin = _rspin("Hide channels sampling slower than this "
                           "(0 = no limit) — also used by the\n"
                           "Defaults button, so 1 Hz channels are never "
                           "pre-checked")
    rate_min_spin.setValue(10)   # default: exclude 1 Hz long-period
    sr.addWidget(rate_min_spin)

    sr.addWidget(_flbl("\u2264"))
    rate_max_spin = _rspin("Hide channels sampling faster than this "
                           "(0 = no limit)")
    sr.addWidget(rate_max_spin)

    sr.addStretch()
    lay.addWidget(search_row)

    cols = ["", "Net", "Network Name", "Sta", "Chan", "Loc", "Dist (km)",
            "Picks", "Rate", "Avail %"]
    tbl = QTableWidget(len(rows), len(cols))
    tbl.setHorizontalHeaderLabels(cols)
    tbl.horizontalHeaderItem(9).setToolTip(
        "Actual waveform availability across ALL queued events (MUSTANG\n"
        "daily percent_availability on each event's day) — 100 means data\n"
        "exists for every event in this import, 40 means you'd get ~40%\n"
        "of them.  Daily granularity.  Falls back to metadata-epoch\n"
        "coverage if MUSTANG is unreachable.  Multi-event imports only.")
    tbl.verticalHeader().setVisible(False)
    tbl.setFont(mono)
    tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; border:none; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"color:{theme.get('FG_DIM')}; border:none; padding:2px; }}")

    def _mk_item(text):
        it = QTableWidgetItem(str(text))
        it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        return it

    # Shopping-cart model: nothing is pre-checked.  The analyst browses
    # with the filters (each narrows the others' options, like store
    # facets), builds the download list via the checkboxes and the
    # Defaults / Vert / Horiz / Infra buttons, and the cart survives
    # switching between filter views — filters never touch check states.
    for r, row in enumerate(rows):
        chk = QTableWidgetItem("")
        chk.setFlags(Qt.ItemFlag.ItemIsEnabled
                     | Qt.ItemFlag.ItemIsSelectable
                     | Qt.ItemFlag.ItemIsUserCheckable)
        chk.setCheckState(Qt.CheckState.Unchecked)
        tbl.setItem(r, 0, chk)
        tbl.setItem(r, 1, _mk_item(row['net']))
        _nn = _mk_item(row.get('netname', ''))
        _nn.setToolTip(row.get('netname', ''))
        tbl.setItem(r, 2, _nn)
        tbl.setItem(r, 3, _mk_item(row['sta']))
        tbl.setItem(r, 4, _mk_item(row['chan']))
        tbl.setItem(r, 5, _mk_item(row['loc'] or '--'))
        _d = row['dist_km']
        tbl.setItem(r, 6, _mk_item(f"{_d:.0f}" if _d >= 0 else "?"))
        tbl.setItem(r, 7, _mk_item(", ".join(row['phases'])))
        _sr = row['srate']
        tbl.setItem(r, 8, _mk_item(f"{_sr:g}" if _sr > 0 else "?"))
        _ap = row.get('avail_pct')
        tbl.setItem(r, 9, _mk_item(f"{_ap:.0f}" if _ap is not None else "—"))

    tbl.resizeColumnsToContents()
    # Long network descriptions: cap the column; full text in the tooltip
    tbl.setColumnWidth(2, min(tbl.columnWidth(2), 220))
    tbl.horizontalHeader().setSectionResizeMode(
        7, QHeaderView.ResizeMode.Stretch)
    lay.addWidget(tbl, 1)

    def _n_checked():
        return sum(1 for r in range(tbl.rowCount())
                   if tbl.item(r, 0).checkState() == Qt.CheckState.Checked)

    dl_btn = QPushButton("")
    cancel_btn = QPushButton("Cancel")
    cancel_all_btn = None
    _cancel_all = [False]
    if remaining > 0:
        cancel_all_btn = QPushButton(f"Cancel All ({remaining + 1})")
        cancel_all_btn.setToolTip(
            f"Cancel this event and all {remaining} remaining event(s) —\n"
            "no more carts, nothing further is downloaded.")

        def _do_cancel_all():
            _cancel_all[0] = True
            dlg.reject()
        cancel_all_btn.clicked.connect(_do_cancel_all)

    def _update_counts():
        n = _n_checked()
        _vis = [r for r in range(tbl.rowCount()) if not tbl.isRowHidden(r)]
        n_vis_sta  = len(set(rows[r]['sta'] for r in _vis))
        n_vis_net  = len(set(rows[r]['net'] for r in _vis))
        n_vis_chan = len(set(rows[r]['chan'] for r in _vis))
        n_vis_ph   = len(set(p for r in _vis for p in rows[r]['phases']))
        count_lbl.setText(
            f"Showing {len(_vis)} of {len(rows)} channels · "
            f"{n_vis_sta} of {len(set(x['sta'] for x in rows))} sta · "
            f"{n_vis_net} net · {n_vis_chan} chan codes · "
            f"{n_vis_ph} phases · {n} checked")
        if download:
            dl_btn.setText(f"Download {n} channel(s)")
        else:
            _n_sta = len(set(
                (rows[r]['net'], rows[r]['sta'])
                for r in range(tbl.rowCount())
                if tbl.item(r, 0).checkState() == Qt.CheckState.Checked))
            dl_btn.setText(f"Keep arrivals for {_n_sta} station(s)")
        dl_btn.setEnabled(n > 0)

    def _on_item_changed(_it):
        # In checked-only view an unchecked row must disappear immediately
        if chk_only.isChecked():
            _apply_filter()
        else:
            _update_counts()

    tbl.itemChanged.connect(_on_item_changed)

    # ── Filtering (faceted: every filter narrows the others) ──────────────
    # skip: 'net' / 'chan' / 'phase' bypasses that combo's own test — used
    # to compute which options a combo should OFFER given all the OTHER
    # filters (standard faceted search).
    def _row_visible(row, skip=None):
        _allowed = _TYPE_TIERS[type_cb.currentIndex()]
        if _allowed is not None and not _allowed(row['chan']):
            return False
        _n = net_e.text().strip().upper()
        if _n and _n not in row['net'].upper():
            return False
        if (skip != 'net' and net_cb.currentText() != "All"
                and row['net'] != net_cb.currentText()):
            return False
        _s = sta_e.text().strip().upper()
        if _s and _s not in row['sta'].upper():
            return False
        if (skip != 'chan' and chan_cb.currentText() != "All"
                and row['chan'] != chan_cb.currentText()):
            return False
        _c2 = chan_e.text().strip().upper()
        if _c2 and _c2 not in row['chan'].upper():
            return False
        if (skip != 'phase' and phase_cb.currentText() != "All"
                and phase_cb.currentText() not in row['phases']):
            return False
        _dmin = dist_min_spin.value()
        if _dmin > 0 and (row['dist_km'] < 0 or row['dist_km'] < _dmin):
            return False
        _dmax = dist_max_spin.value()
        if _dmax > 0 and (row['dist_km'] < 0 or row['dist_km'] > _dmax):
            return False
        _rmin = rate_min_spin.value()
        if _rmin > 0 and (row['srate'] <= 0 or row['srate'] < _rmin):
            return False
        _rmax = rate_max_spin.value()
        if _rmax > 0 and (row['srate'] <= 0 or row['srate'] > _rmax):
            return False
        if row.get('npick', 0) < int(npick_spin.value()):
            return False
        return True

    def _apply_filter():
        _co = chk_only.isChecked()
        for r in range(tbl.rowCount()):
            hide = not _row_visible(rows[r])
            if not hide and _co:
                hide = (tbl.item(r, 0).checkState()
                        != Qt.CheckState.Checked)
            tbl.setRowHidden(r, hide)
        _update_counts()

    def _refill_combos():
        """Faceted cascade: each combo offers only the values present in
        rows passing all the OTHER filters (a combo never narrows its own
        list, so a choice can always be broadened back out).  The current
        selection is preserved when it survives, else it resets to All."""
        for cb, key, getter in (
                (net_cb,   'net',   lambda x: (x['net'],)),
                (chan_cb,  'chan',  lambda x: (x['chan'],)),
                (phase_cb, 'phase', lambda x: x['phases'])):
            vals = sorted(set(v for x in rows
                              if _row_visible(x, skip=key)
                              for v in getter(x)))
            cur = cb.currentText()
            cb.blockSignals(True)
            cb.clear()
            cb.addItem("All")
            cb.addItems(vals)
            if cur in vals:
                cb.setCurrentText(cur)
            cb.blockSignals(False)

    def _on_filter_changed(*_):
        _refill_combos()
        _apply_filter()

    chk_only.toggled.connect(lambda _b: _apply_filter())

    for _w in (type_cb, net_cb, chan_cb, phase_cb):
        _w.currentTextChanged.connect(_on_filter_changed)
    for _w in (net_e, sta_e, chan_e):
        _w.textChanged.connect(_on_filter_changed)
    for _w in (dist_min_spin, dist_max_spin, rate_max_spin):
        _w.valueChanged.connect(_on_filter_changed)
    # npick / rate_min also feed the Defaults rule — connected below

    # Space toggles the checkbox of every highlighted row (shift/ctrl-click
    # a block, hit space).  Target state = opposite of the first row's.
    def _toggle_highlighted():
        sel_rows = sorted(set(ix.row() for ix in tbl.selectedIndexes()
                              if not tbl.isRowHidden(ix.row())))
        if not sel_rows:
            return
        new_state = (Qt.CheckState.Unchecked
                     if tbl.item(sel_rows[0], 0).checkState()
                     == Qt.CheckState.Checked
                     else Qt.CheckState.Checked)
        tbl.blockSignals(True)
        for r in sel_rows:
            tbl.item(r, 0).setCheckState(new_state)
        tbl.blockSignals(False)
        _on_item_changed(None)

    _space_sc = QShortcut(QKeySequence(Qt.Key.Key_Space), tbl)
    _space_sc.setContext(Qt.ShortcutContext.WidgetShortcut)
    _space_sc.activated.connect(_toggle_highlighted)

    # Quick-select row + window spinboxes
    btn_row = QWidget()
    br = QHBoxLayout(btn_row)
    br.setContentsMargins(0, 0, 0, 0)
    br.setSpacing(6)

    def _set_all(state_fn, visible_only=True):
        """state_fn(row_index) → bool checked."""
        tbl.blockSignals(True)
        for r in range(tbl.rowCount()):
            if visible_only and tbl.isRowHidden(r):
                continue
            tbl.item(r, 0).setCheckState(
                Qt.CheckState.Checked if state_fn(r)
                else Qt.CheckState.Unchecked)
        tbl.blockSignals(False)
        _update_counts()

    def _apply_defaults(visible_only=True):
        # Rank only among the rows currently shown, so filtering out e.g.
        # the 200 sps channel makes Defaults pick the best remaining rate
        # for that station instead of silently checking nothing.
        vis = [r for r in range(len(rows))
               if not (visible_only and tbl.isRowHidden(r))]
        sel_sub = _default_selection([rows[r] for r in vis],
                                     int(npick_spin.value()),
                                     rate_min_spin.value())
        sel = {vis[i] for i in sel_sub}
        _set_all(lambda r: r in sel, visible_only)

    # Picks ≥ N and Rate ≥ only filter the view; check states are changed
    # solely by the user or the Defaults/Vert/Horiz/Infra/All/None buttons
    # (which read the current spin values when clicked).
    npick_spin.valueChanged.connect(_on_filter_changed)
    rate_min_spin.valueChanged.connect(_on_filter_changed)

    def _check_best(match_fn, group_fn):
        """ADD the best channel per group among the VISIBLE rows to the
        current selection — nothing is unchecked (cart model).

        match_fn(chan_code) → include the row; group_fn(row, chan_code) →
        group key (best one per group wins).  Ranking mirrors Defaults:
        prefer *H* monitoring / infrasound-F sensors, then highest sample
        rate, broadband over short-period.  Rate ≥ is respected.
        """
        _rmin = rate_min_spin.value()
        groups = {}
        for r in range(tbl.rowCount()):
            if tbl.isRowHidden(r):
                continue
            c = rows[r]['chan'].upper()
            if len(c) < 3 or c[0] not in _FAST_BANDS:
                continue
            if not match_fn(c):
                continue
            if _rmin > 0 and rows[r]['srate'] < _rmin:
                continue
            groups.setdefault(group_fn(rows[r], c), []).append(r)
        sel = set()
        for idxs in groups.values():
            def _rank(i):
                c = rows[i]['chan'].upper()
                is_h = len(c) > 1 and c[1] == 'H'
                pref = ({'F': 2, 'B': 1}.get(c[2], 0)
                        if c[1] == 'D' else 0)
                is_bb = c[0] in "FCHBM"   # broadband beats short-period
                return (pref, 1 if is_h else 0, rows[i]['srate'],
                        1 if is_bb else 0)
            sel.add(max(idxs, key=_rank))
        tbl.blockSignals(True)
        for r in sel:
            tbl.item(r, 0).setCheckState(Qt.CheckState.Checked)
        tbl.blockSignals(False)
        _on_item_changed(None)

    def _check_verticals():
        """Best seismic vertical (Z) per station among the rows shown."""
        _check_best(
            lambda c: c[1] in _SEIS_INSTR and c[2] == 'Z',
            lambda row, c: (row['net'], row['sta']))

    def _check_horizontals():
        """Best seismic horizontal (N/E/1/2) per station/component among
        the rows shown."""
        _check_best(
            lambda c: c[1] in _SEIS_INSTR and c[2] != 'Z',
            lambda row, c: (row['net'], row['sta'], c[2]))

    def _check_infrasound():
        """Best infrasound channel per station among the rows shown —
        barometric (?DO/?DI) is weather, hydrophones (?DH) are Hydro."""
        _check_best(
            _is_infra,
            lambda row, c: (row['net'], row['sta']))

    def _check_hydro():
        """Best hydrophone channel (?DH) per station among the rows
        shown."""
        _check_best(
            _is_hydro,
            lambda row, c: (row['net'], row['sta']))

    def _check_loaded():
        """ADD channels matching the traces currently loaded on the canvas
        (ignores the view filters — the point is to mirror the canvas).
        Exact net/sta/loc/chan matches first; for loaded stations whose
        exact channel isn't listed, the best-ranked channel per station
        (Z preferred, then *H*, then sample rate) is checked instead."""
        loaded_chans, loaded_stas = set(), set()
        for tr in (_st.state.get("unique_traces") or []):
            s = tr.stats
            loaded_chans.add((str(s.network), str(s.station),
                              str(s.location or ''), str(s.channel)))
            loaded_stas.add((str(s.network), str(s.station)))
        if not loaded_stas:
            return
        sel, hit = set(), set()
        for r in range(tbl.rowCount()):
            row = rows[r]
            key = (row['net'], row['sta'], row['loc'] or '', row['chan'])
            if key in loaded_chans:
                sel.add(r)
                hit.add((row['net'], row['sta']))
        # Fallback: loaded stations with no exact channel row (loc/epoch
        # differences) — best-ranked channel per station
        groups = {}
        for r in range(tbl.rowCount()):
            ns = (rows[r]['net'], rows[r]['sta'])
            if ns in loaded_stas and ns not in hit:
                groups.setdefault(ns, []).append(r)
        for idxs in groups.values():
            def _rank(i):
                c = rows[i]['chan'].upper()
                return (1 if c.endswith('Z') else 0,
                        1 if len(c) > 1 and c[1] == 'H' else 0,
                        rows[i]['srate'])
            sel.add(max(idxs, key=_rank))
        if not sel:
            return
        tbl.blockSignals(True)
        for r in sel:
            tbl.item(r, 0).setCheckState(Qt.CheckState.Checked)
        tbl.blockSignals(False)
        _on_item_changed(None)

    for label, fn in (("Defaults", "defaults"),
                      ("Vert", "vert"),
                      ("Horiz", "horiz"),
                      ("Infra", "infra"),
                      ("Hydro", "hydro"),
                      ("Loaded", "loaded"),
                      ("All", lambda r: True),
                      ("None", lambda r: False)):
        b = QPushButton(label)
        b.setFont(mono)
        b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; padding:2px 8px;")
        if fn == "defaults":
            b.clicked.connect(lambda _c=False: _apply_defaults())
        elif fn == "vert":
            b.setToolTip(
                "Additionally check the best seismic vertical (Z) per\n"
                "station among the rows currently shown — broadband and\n"
                "higher sample rates preferred.")
            b.clicked.connect(lambda _c=False: _check_verticals())
        elif fn == "horiz":
            b.setToolTip(
                "Additionally check the best seismic horizontal (N/E/1/2)\n"
                "per station/component among the rows currently shown —\n"
                "same ranking as Vert, which covers verticals only.")
            b.clicked.connect(lambda _c=False: _check_horizontals())
        elif fn == "infra":
            b.setToolTip(
                "Additionally check the best infrasound channel (?DF) per\n"
                "station among the rows currently shown. Barometric\n"
                "(?DO/?DI) counts as Weather, hydrophones (?DH) as Hydro.")
            b.clicked.connect(lambda _c=False: _check_infrasound())
        elif fn == "hydro":
            b.setToolTip(
                "Additionally check the best hydrophone channel (?DH) per\n"
                "station among the rows currently shown.")
            b.clicked.connect(lambda _c=False: _check_hydro())
        elif fn == "loaded":
            b.setToolTip(
                "Additionally check the channels matching the traces\n"
                "currently loaded on the canvas (regardless of filters) —\n"
                "e.g. keep only arrivals for stations you already have.")
            b.clicked.connect(lambda _c=False: _check_loaded())
        else:
            b.clicked.connect(lambda _c=False, f=fn: _set_all(f))
        br.addWidget(b)

    _map_overlay = [None]

    def _send_to_map():
        # Unique stations among checked rows; if nothing is checked yet
        # (empty cart), fall back to the currently-visible rows.
        _checked = [rows[r] for r in range(tbl.rowCount())
                    if tbl.item(r, 0).checkState() == Qt.CheckState.Checked]
        _pool = _checked if _checked else [r for r in rows if _row_visible(r)]
        pts, lbls, seen = [], [], set()
        for row in _pool:
            la, lo = row.get('stla'), row.get('stlo')
            if la is None or lo is None or row['sta'] in seen:
                continue
            seen.add(row['sta'])
            pts.append((float(la), float(lo)))
            lbls.append(row['sta'])
        if not pts:
            return
        try:
            from .map_dialog import (map_dialog, add_overlay_points,
                                     remove_preview_marker)
            map_dialog()
            if _map_overlay[0] is not None:
                remove_preview_marker(_map_overlay[0])
            items = add_overlay_points(
                pts, symbol='t1', color=theme.get('MAP_PREVIEW_EVENT'),
                labels=lbls, size=11) or []
            # Event star for context
            _ela = orig.get('lat'); _elo = orig.get('lon')
            if _ela or _elo:
                ev_items = add_overlay_points(
                    [(float(_ela), float(_elo))], symbol='star',
                    color=theme.get('MAP_EVENT'), size=18)
                if ev_items:
                    items.extend(ev_items)
            _map_overlay[0] = items
            print(f"  [AVAIL] sent {len(pts)} station(s) to map")
        except Exception as exc:
            print(f"  [AVAIL] send to map: {exc}")

    map_b = QPushButton("Send to Map")
    map_b.setFont(mono)
    map_b.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; padding:2px 8px;")
    map_b.setToolTip("Plot the checked stations (and the event) on the map.\n"
                     "If nothing is checked, plots the currently-shown "
                     "stations.")
    map_b.clicked.connect(_send_to_map)
    br.addWidget(map_b)

    def _clear_map_overlay(_r=None):
        if _map_overlay[0] is not None:
            try:
                from .map_dialog import remove_preview_marker
                remove_preview_marker(_map_overlay[0])
            except Exception as exc:
                print(f"  [AVAIL] overlay cleanup: {exc}")
            _map_overlay[0] = None

    dlg.finished.connect(_clear_map_overlay)

    br.addStretch()

    _spin_css = (f"background:{theme.get('BG_INPUT')}; "
                 f"color:{theme.fg_for(theme.get('BG_INPUT'))}; border:none;")
    win_lbl = QLabel("window:")
    win_lbl.setFont(mono)
    win_lbl.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    br.addWidget(win_lbl)
    # shown in SECONDS (as in the FDSN download form); callers pass and
    # get minutes — converted here
    pre_s = QDoubleSpinBox()
    pre_s.setRange(0, WINDOW_MAX_S); pre_s.setValue(pre_default * 60.0)
    pre_s.setDecimals(0); pre_s.setSingleStep(60)
    pre_s.setPrefix("pre "); pre_s.setSuffix(" s")
    pre_s.setFont(mono)
    _fit_spin_width(pre_s, f"pre {WINDOW_MAX_S} s")
    pre_s.setToolTip(f"Seconds before the origin (max {WINDOW_MAX_S} = 1 day).")
    pre_s.setStyleSheet(_spin_css)
    br.addWidget(pre_s)
    post_s = QDoubleSpinBox()
    post_s.setRange(0, WINDOW_MAX_S); post_s.setValue(post_default * 60.0)
    post_s.setDecimals(0); post_s.setSingleStep(60)
    post_s.setPrefix("post "); post_s.setSuffix(" s")
    post_s.setFont(mono)
    _fit_spin_width(post_s, f"post {WINDOW_MAX_S} s")
    post_s.setToolTip(f"Seconds after the origin (max {WINDOW_MAX_S} = 1 day).")
    post_s.setStyleSheet(_spin_css)
    br.addWidget(post_s)
    lay.addWidget(btn_row)

    # Bottom buttons
    bb = QWidget()
    bl = QHBoxLayout(bb)
    bl.setContentsMargins(0, 0, 0, 0)
    apply_all_cb = None
    if remaining > 0:
        apply_all_cb = QCheckBox(
            f"Apply this selection to all {remaining} remaining event(s)")
        apply_all_cb.setFont(mono)
        apply_all_cb.setStyleSheet(f"color:{theme.get('FG_TEXT')};")
        apply_all_cb.setToolTip(
            "Skip the per-event cart for the remaining events and reuse\n"
            "this net/sta/loc/chan selection and pre/post window wherever\n"
            "those channels are available")
        bl.addWidget(apply_all_cb)
    bl.addStretch()
    _btns = ([dl_btn, cancel_btn, cancel_all_btn] if cancel_all_btn
             else [dl_btn, cancel_btn])
    for b in _btns:
        b.setFont(mono)
        b.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; padding:3px 12px;")
        bl.addWidget(b)
    lay.addWidget(bb)

    dl_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    _on_filter_changed()

    # NO Qt modality: even WindowModal blocks every window that shares
    # an ancestor with the cart — the map dialog and the cart are both
    # transient children of the main window, so WindowModal froze the
    # map (defeating Send to Map).  Instead the cart runs non-modal and
    # blocks the import flow with a local QEventLoop; the bulletin
    # dialog (passed as `parent`) is disabled manually to prevent
    # re-entering the import flow.  The app-modal FDSN caller path
    # still uses exec() — its own modality already locks everything.
    try:
        if parent is not None and not _caller_modal:
            parent.setEnabled(False)
            # Parented to the main window, the cart would center there —
            # keep it over the bulletin dialog it belongs to instead.
            _pg = parent.frameGeometry()
            dlg.move(_pg.center().x() - dlg.width() // 2,
                     _pg.center().y() - dlg.height() // 2)
            # Activating the cart raises its parent (the MAIN window)
            # above the bulletin dialog — restore the stacking order
            # once the cart is up: bulletin above main, cart on top.
            QTimer.singleShot(0, lambda: (parent.raise_(), dlg.raise_(),
                                          dlg.activateWindow()))
        if _caller_modal:
            _result = dlg.exec()
        else:
            from PySide6.QtCore import QEventLoop
            _loop = QEventLoop()
            dlg.finished.connect(_loop.quit)
            dlg.show()
            _loop.exec()
            _result = dlg.result()
        if _result != QDialog.DialogCode.Accepted:
            return CANCEL_ALL if _cancel_all[0] else None
    finally:
        if parent is not None and not _caller_modal:
            parent.setEnabled(True)
            parent.raise_()
            parent.activateWindow()

    sel = [(rows[r]['net'], rows[r]['sta'], rows[r]['loc'], rows[r]['chan'],
            rows[r].get('dist_km', 0.0))
           for r in range(tbl.rowCount())
           if tbl.item(r, 0).checkState() == Qt.CheckState.Checked]
    if remaining > 0:
        return (sel, pre_s.value() / 60.0, post_s.value() / 60.0,
                apply_all_cb.isChecked())
    return sel, pre_s.value() / 60.0, post_s.value() / 60.0


_HELP_HTML = """
<h3>Bulletin Import — Quick Guide</h3>

<h4>Workflow</h4>
<ol>
<li><b>Search</b> — query the ISC bulletin by date, magnitude, region
    (lat/lon/radius) and contributor.</li>
<li><b>Bulletin Only</b> — write the checked events (origins, arrivals,
    magnitudes, associations) into the project database.  The per-event
    <b>channel availability</b> cart gates which stations' arrivals are
    kept (use <b>All</b> for the full bulletin, <b>Loaded</b> for just
    the stations on the canvas) — the rest are pruned.  No waveforms
    are downloaded.</li>
<li><b>Bulletin + Waveform Data</b> — identical, but also fetches
    waveforms for the checked channels over the Pre/Post window.</li>
</ol>
<p>The <b>Net</b> / <b>Sta</b> fields next to Pre/Post restrict the
availability search <i>before</i> anything is queried (comma lists,
<b>*</b> and <b>?</b> wildcards) — e.g. Sta = <b>COLA</b> pulls many
events for a single station without shopping the full per-event channel
list.  Arrivals for stations outside the filter are pruned by the cart
as usual.  With <b>Bulletin + Waveform Data</b>, events that end up with
no waveforms (no matching channels, or no data returned) have their
origins <b>removed</b> — no orphans; with <b>Bulletin Only</b> they are
kept.  <b>Max</b> caps how many imported events go through the cart /
download in one pass.  When several events are queued, the cart offers
<b>Apply this selection to all remaining event(s)</b> — the same
net/sta/loc/chan set and pre/post window are reused wherever available,
without further prompting.</p>
<p>When traces are already loaded on the canvas (e.g. pulling a second
agency's origin for the same event), both buttons first ask whether to
keep only arrivals for the <b>loaded stations</b> — Bulletin Only then
finishes immediately, while Bulletin + Waveform Data shows the cart
restricted to those stations so any additional coverage can be grabbed.
Choose <b>Choose stations…</b> for the full cart instead.</p>

<h4>Contributor</h4>
<p>Filters which agency's solutions the ISC bulletin returns
(e.g. <b>IDC</b> is the CTBTO Reviewed Event Bulletin, the one that
carries infrasound-associated arrivals).  It is purely a filter on the
ISC database — it does not change where any request is sent.</p>

<h4>Channel availability dialog</h4>
<p>Works like a shopping cart: <b>nothing is pre-checked</b>.  Use the
filters to browse and the buttons to grab the best channels from
whatever is currently shown; checks accumulate across filter changes.</p>
<ul>
<li><b>Filters cascade</b> — the Net / Chan / Phase dropdowns each offer
    only the values available under the other current filters, like a
    faceted online-store search.</li>
<li><b>Filters never touch checks</b> — they only hide rows; checked
    rows stay checked, and hidden-but-checked rows still download.
    Use <b>Show checked only</b> to review the cart.</li>
<li><b>Defaults</b> — one channel per station/component: fast-band
    seismic verticals and non-seismic (e.g. infrasound) channels,
    preferring *H* monitoring channels, then highest sample rate.
    Uses the current <b>Picks ≥</b> and <b>Rate ≥</b> spinner
    values when clicked.</li>
<li><b>Vert / Horiz / Infra / Hydro</b> — additionally check the best
    seismic vertical (Z), best seismic horizontal (N/E/1/2) per
    component, best infrasound (?DF), or best hydrophone (?DH) channel
    per station among the rows shown.  Barometric pressure (?DO/?DI)
    is classed as Weather.</li>
<li><b>Loaded</b> — check the channels matching the traces currently
    loaded on the canvas (regardless of filters) — handy for keeping
    only arrivals for stations you already have.</li>
<li><b>All / None</b> — check/uncheck the rows currently shown.</li>
<li><b>Space bar</b> toggles all highlighted rows.</li>
<li>Infrasound channels are listed for every event regardless of picks
    (bulletin arrivals are mostly seismic) — set Picks ≥ 0 or
    Types = Infra to see them.</li>
</ul>

<h4>Data sources &amp; network access</h4>
<p>This workflow contacts exactly <b>two endpoints</b>, both over HTTPS:</p>
<ul>
<li><b>isc.ac.uk</b> — the ISC web service, for event bulletins.
    All contributor data is served from ISC's own database; the
    contributor selection never routes a request anywhere else.</li>
<li><b>EarthScope (IRIS DMC)</b> FDSN web service — for station
    metadata and waveform downloads.</li>
</ul>
<p>No other hosts are contacted, and no federated/routed FDSN clients
are used.</p>
"""


def _show_bulletin_help(parent):
    """Non-modal quick-guide pop-up for the bulletin import workflow.

    Must NOT use exec(): the import flow pumps events, and an app-modal
    help loop nested around the (later) availability-cart loop deadlocks
    the whole app — the cart can't be clicked, so its loop never exits,
    so the help loop can't return either.
    """
    from PySide6.QtWidgets import QTextBrowser
    dlg = QDialog(parent)
    dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dlg.setWindowTitle("Bulletin Import — Help")
    dlg.resize(560, 620)
    dlg.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    lay = QVBoxLayout(dlg)

    txt = QTextBrowser()
    txt.setOpenExternalLinks(False)
    _bg = theme.get('BG_INPUT')
    txt.setStyleSheet(
        f"QTextBrowser {{ background:{_bg}; color:{theme.fg_for(_bg)}; "
        f"border:none; padding:8px; }}"
        # the bare background rule kills native scrollbar painting — restyle it
        f"QScrollBar:vertical {{ background:{theme.get('BG_PANEL')}; width:12px; border:none; }}"
        f"QScrollBar::handle:vertical {{ background:{theme.get('BORDER')}; border-radius:6px; margin:2px; }}"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }"
        "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:none; }")
    txt.setHtml(_HELP_HTML)
    lay.addWidget(txt)

    ok = QPushButton("Close")
    ok.setStyleSheet(
        f"background:{_bg}; color:{theme.fg_for(_bg)}; "
        f"border:none; padding:4px 14px;")
    ok.clicked.connect(dlg.close)
    lay.addWidget(ok, alignment=Qt.AlignmentFlag.AlignRight)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()


def _loaded_dup(net, sta, chan, t0, t1, loc=''):
    """True if a currently loaded trace already covers ≥80% of [t0, t1]
    for the same sta/chan (net/loc compared only when both sides know
    them).  The window is per-event, so a station that saw two loaded
    origins still downloads a separate trace for each event window —
    only a re-run over the same event window is treated as a duplicate."""
    need = max(1.0, (t1 - t0) * 0.8)
    for tr in _st.state.get('unique_traces', []) or []:
        s = tr.stats
        if s.station != sta or s.channel != chan:
            continue
        _net = (net or '').strip()
        if _net and _net != '*' and s.network and s.network != _net:
            continue
        _loc = (loc or '').strip()
        if _loc and _loc != '*' and (s.location or '').strip() \
                and (s.location or '').strip() != _loc:
            continue
        ov = min(float(s.endtime), t1) - max(float(s.starttime), t0)
        if ov >= need:
            return True
    return False


def bulletin_dialog():
    """Open the ISC/IDC Bulletin Import dialog."""
    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Import Bulletin")
    dlg.resize(900, 550)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)

    mono = QFont("Arial", 12)

    def _lbl(text):
        l = QLabel(text); l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    def _entry(default, w=140):
        e = QLineEdit(str(default)); e.setFont(mono); e.setFixedWidth(w)
        e.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:2px 5px;")
        return e

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    # ── Query parameters ──────────────────────────────────────────────────
    row1 = QWidget(); row1.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r1 = QHBoxLayout(row1); r1.setContentsMargins(0, 0, 0, 0); r1.setSpacing(6)

    # Pre-fill time range from current view or traces
    _now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    _t0_default = (_now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    _t1_default = _now.strftime("%Y-%m-%dT%H:%M:%S")

    pw = _st.state.get("canvas")
    if pw is not None:
        try:
            vr = pw.viewRange()[0]
            if vr[1] - vr[0] > 1:
                from obspy import UTCDateTime
                _t0_default = str(UTCDateTime(vr[0]))[:19]
                _t1_default = str(UTCDateTime(vr[1]))[:19]
        except Exception:
            pass

    r1.addWidget(_lbl("Start (UTC):"))
    t0_e = _entry(_t0_default, 170)
    r1.addWidget(t0_e)
    r1.addWidget(_lbl("End (UTC):"))
    t1_e = _entry(_t1_default, 170)
    r1.addWidget(t1_e)
    r1.addWidget(_lbl("Min mag:"))
    mag_min_e = _entry("4.0", 50)
    r1.addWidget(mag_min_e)
    r1.addWidget(_lbl("Max mag:"))
    mag_max_e = _entry("9.0", 50)
    r1.addWidget(mag_max_e)
    r1.addStretch()
    outer.addWidget(row1)

    # Row 2: spatial + contributor + search
    row2 = QWidget(); row2.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    r2 = QHBoxLayout(row2); r2.setContentsMargins(0, 0, 0, 0); r2.setSpacing(6)

    r2.addWidget(_lbl("Lat:"))
    lat_e = _entry("", 60)
    r2.addWidget(lat_e)
    r2.addWidget(_lbl("Lon:"))
    lon_e = _entry("", 60)
    r2.addWidget(lon_e)
    r2.addWidget(_lbl("Radius (°):"))
    rad_e = _entry("", 50)
    r2.addWidget(rad_e)

    _combo_ss = (
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")

    r2.addWidget(_lbl("Catalog:"))
    server_combo = QComboBox()
    server_combo.setFont(mono)
    server_combo.setStyleSheet(_combo_ss)
    server_combo.addItems(["ISC", "NEIC (USGS)"])
    server_combo.setToolTip(
        "Catalog server queried via FDSN:\n"
        "ISC — isc.ac.uk (reviewed ~24 mo behind; contributor filter below)\n"
        "NEIC (USGS) — earthquake.usgs.gov ComCat (near-real-time;\n"
        "phases fetched per event at import time)")
    r2.addWidget(server_combo)

    r2.addWidget(_lbl("Contributor:"))
    contrib_combo = QComboBox()
    contrib_combo.setFont(mono)
    contrib_combo.setStyleSheet(_combo_ss)
    contrib_combo.addItems([
        "Any", "ISC", "IDC", "GCMT", "NEIC", "CSEM", "JMA", "GFZ",
        "BJI", "MOS",
    ])
    contrib_combo.setToolTip(
        "ISC bulletin contributor agency:\n"
        "IDC — CTBTO REB (includes infrasound arrays)\n"
        "NEIC — USGS  ·  CSEM — EMSC  ·  JMA — Japan\n"
        "GFZ — GEOFON  ·  BJI — China  ·  MOS — Russia")
    r2.addWidget(contrib_combo)
    # Contributor filter is an ISC concept — grey it out for NEIC
    server_combo.currentTextChanged.connect(
        lambda t: contrib_combo.setEnabled(t == "ISC"))

    search_btn = QPushButton("Search")
    search_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    search_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; "
        f"border:none; padding:4px 14px;")
    r2.addWidget(search_btn)
    r2.addStretch()
    outer.addWidget(row2)

    # ── Status ────────────────────────────────────────────────────────────
    stat_lbl = QLabel("Enter search parameters and click Search.")
    stat_lbl.setFont(mono)
    stat_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    stat_lbl.setWordWrap(True)
    outer.addWidget(stat_lbl)

    # Indeterminate activity bar — visible while a search/fetch/download
    # worker is running so it's obvious the dialog is still working.
    from PySide6.QtWidgets import QProgressBar
    busy_bar = QProgressBar()
    busy_bar.setRange(0, 0)          # indeterminate "barber pole"
    busy_bar.setTextVisible(False)
    busy_bar.setFixedHeight(6)
    busy_bar.setStyleSheet(
        f"QProgressBar {{ background:{theme.get('BG_INPUT')}; "
        f"border:none; }}"
        f"QProgressBar::chunk {{ background:{theme.get('ACCENT')}; }}")
    busy_bar.hide()
    outer.addWidget(busy_bar)

    def _busy(on: bool):
        busy_bar.setVisible(on)
        # Lock ALL action buttons while a worker is pulling data — opening
        # another pop-up (e.g. Help) mid-run nests event loops and can
        # deadlock the whole app (only escape was kill -9).
        if on:
            for b in (search_btn, import_btn, fetch_btn, map_btn, help_btn):
                b.setEnabled(False)
        else:
            search_btn.setEnabled(True)
            help_btn.setEnabled(True)
            _has = tbl.rowCount() > 0
            import_btn.setEnabled(_has)
            fetch_btn.setEnabled(_has)
            map_btn.setEnabled(_has)

    # ── Results table ─────────────────────────────────────────────────────
    _COLS = ["", "Time (UTC)", "Lat", "Lon", "Depth (km)", "Mag", "Type",
             "Author", "# Arrivals"]
    tbl = QTableWidget()
    tbl.setColumnCount(len(_COLS))
    tbl.setHorizontalHeaderLabels(_COLS)
    tbl.setFont(QFont("Arial", 11))
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_TABLE')}; "
        f"  color:{theme.get('FG_TEXT')}; border:none; "
        f"  gridline-color:{theme.get('BORDER')}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"  color:{theme.get('FG_DIM')}; "
        f"  border:none; padding:2px 4px; }}")
    tbl.verticalHeader().setVisible(False)
    tbl.setSelectionBehavior(tbl.SelectionBehavior.SelectRows)
    tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    tbl.setSortingEnabled(True)
    tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    outer.addWidget(tbl, stretch=1)

    # ── Button row ────────────────────────────────────────────────────────
    bot_w = QWidget(); bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w)
    bot_l.setContentsMargins(0, 2, 0, 0); bot_l.setSpacing(6)

    sel_all_btn = QPushButton("All")
    sel_none_btn = QPushButton("None")
    for _sb in (sel_all_btn, sel_none_btn):
        _sb.setFont(mono)
        _sb.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:2px 8px;")
        _sb.setFixedWidth(48)
    bot_l.addWidget(sel_all_btn)
    bot_l.addWidget(sel_none_btn)

    map_btn = QPushButton("Send to Map")
    map_btn.setFont(mono)
    map_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 10px;")
    map_btn.setToolTip("Plot the loaded events as points on the map")
    map_btn.setEnabled(False)
    bot_l.addWidget(map_btn)
    bot_l.addStretch()

    import_btn = QPushButton("Bulletin Only")
    import_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    import_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')}; "
        f"color:{theme.fg_for(theme.get('SUCCESS'))}; "
        f"border:none; padding:4px 14px;")
    import_btn.setToolTip(
        "Write the checked events (origins, arrivals, magnitudes) into "
        "the project database — the channel cart gates which stations' "
        "arrivals are kept, but no waveforms are downloaded")
    import_btn.setEnabled(False)
    bot_l.addWidget(import_btn)

    bot_l.addWidget(_lbl("Max:"))
    cap_spin = QSpinBox()
    cap_spin.setRange(1, 999999); cap_spin.setValue(20)
    cap_spin.setToolTip(
        "Maximum number of checked events to import and run through the\n"
        "channel cart / waveform download in one pass (checked events\n"
        "beyond the cap are not imported)")
    cap_spin.setStyleSheet(
        f"QSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for(theme.get('BG_INPUT'))};border:none;padding:2px;}}")
    cap_spin.setFont(mono); cap_spin.setFixedWidth(52)
    bot_l.addWidget(cap_spin)

    bot_l.addWidget(_lbl("Net:"))
    net_edit = _entry("*", 60)
    net_edit.setToolTip(
        "Restrict the waveform availability search to these networks\n"
        "(comma list, * and ? wildcards, e.g. IU,AK) — arrivals for\n"
        "excluded stations are still pruned by the channel cart")
    bot_l.addWidget(net_edit)

    bot_l.addWidget(_lbl("Sta:"))
    sta_edit = _entry("*", 80)
    sta_edit.setToolTip(
        "Restrict the waveform availability search to these stations\n"
        "(comma list, * and ? wildcards, e.g. COLA or I53*) — use this\n"
        "to pull many events for a single station without shopping the\n"
        "full per-event channel list")
    bot_l.addWidget(sta_edit)

    _dist_ss = (
        f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for(theme.get('BG_INPUT'))};border:none;padding:2px;}}")
    bot_l.addWidget(_lbl("Dist \u2265"))
    dist_lo_spin = QDoubleSpinBox()
    dist_lo_spin.setRange(0, 180); dist_lo_spin.setValue(0)
    dist_lo_spin.setSuffix("\u00b0"); dist_lo_spin.setDecimals(1)
    dist_lo_spin.setSingleStep(1)
    dist_lo_spin.setToolTip(
        "Station distance ring: exclude stations closer than this to the\n"
        "event (degrees, 0 = no limit).  Applied BEFORE the channel cart\n"
        "is built, so excluded stations never appear in it.  Stations\n"
        "with picks but unknown coordinates are always kept.")
    dist_lo_spin.setStyleSheet(_dist_ss)
    dist_lo_spin.setFont(mono); dist_lo_spin.setFixedWidth(64)
    bot_l.addWidget(dist_lo_spin)

    bot_l.addWidget(_lbl("\u2264"))
    dist_hi_spin = QDoubleSpinBox()
    dist_hi_spin.setRange(0, 180); dist_hi_spin.setValue(0)
    dist_hi_spin.setSuffix("\u00b0"); dist_hi_spin.setDecimals(1)
    dist_hi_spin.setSingleStep(1)
    dist_hi_spin.setToolTip(
        "Station distance ring: exclude stations farther than this from\n"
        "the event (degrees, 0 = no limit).  Applied BEFORE the channel\n"
        "cart is built, so excluded stations never appear in it.  Stations\n"
        "with picks but unknown coordinates are always kept.")
    dist_hi_spin.setStyleSheet(_dist_ss)
    dist_hi_spin.setFont(mono); dist_hi_spin.setFixedWidth(64)
    bot_l.addWidget(dist_hi_spin)

    bot_l.addWidget(_lbl("Pre:"))
    pre_spin = QDoubleSpinBox()
    pre_spin.setRange(0, WINDOW_MAX_S / 60); pre_spin.setValue(15); pre_spin.setSuffix(" min")
    pre_spin.setDecimals(0); pre_spin.setSingleStep(5)
    pre_spin.setToolTip("Minutes before origin time to start waveform download")
    pre_spin.setStyleSheet(
        f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for(theme.get('BG_INPUT'))};border:none;padding:2px;}}")
    pre_spin.setFont(mono)
    _fit_spin_width(pre_spin, f"{WINDOW_MAX_S // 60} min")
    bot_l.addWidget(pre_spin)

    bot_l.addWidget(_lbl("Post:"))
    post_spin = QDoubleSpinBox()
    post_spin.setRange(0, WINDOW_MAX_S / 60); post_spin.setValue(40); post_spin.setSuffix(" min")
    post_spin.setDecimals(0); post_spin.setSingleStep(5)
    post_spin.setToolTip("Minutes after origin time to end waveform download")
    post_spin.setStyleSheet(
        f"QDoubleSpinBox{{background:{theme.get('BG_INPUT')};"
        f"color:{theme.fg_for(theme.get('BG_INPUT'))};border:none;padding:2px;}}")
    post_spin.setFont(mono)
    _fit_spin_width(post_spin, f"{WINDOW_MAX_S // 60} min")
    bot_l.addWidget(post_spin)

    fetch_btn = QPushButton("Bulletin + Waveform Data")
    fetch_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    fetch_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')}; "
        f"color:{theme.fg_for(theme.get('SUCCESS'))}; "
        f"border:none; padding:4px 14px;")
    fetch_btn.setToolTip(
        "Import the checked events and fetch waveforms over the Pre/Post "
        "window — only arrivals for the stations you select for download "
        "are kept")
    fetch_btn.setEnabled(False)
    bot_l.addWidget(fetch_btn)

    help_btn = QPushButton("Help")
    help_btn.setFont(mono)
    help_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:4px 14px;")
    help_btn.clicked.connect(lambda: _show_bulletin_help(dlg))
    bot_l.addWidget(help_btn)

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # ── State ─────────────────────────────────────────────────────────────
    _catalog = [None]        # ObsPy Catalog from last search
    _catalog_src = ["ISC"]   # which server produced it (auth strings, phases)
    _map_overlay = [None]   # plot items from last Send to Map

    # ── Send to Map ───────────────────────────────────────────────────────
    def _send_to_map():
        cat = _catalog[0]
        if cat is None or len(cat) == 0:
            return
        pts = []
        for ev in cat:
            orig = ev.preferred_origin() or (ev.origins[0] if ev.origins else None)
            if orig is None or orig.latitude is None or orig.longitude is None:
                continue
            pts.append((float(orig.latitude), float(orig.longitude)))
        if not pts:
            stat_lbl.setText("No event coordinates to plot.")
            return
        try:
            from .map_dialog import (map_dialog, add_overlay_points,
                                     remove_preview_marker)
            map_dialog()
            if _map_overlay[0] is not None:
                remove_preview_marker(_map_overlay[0])
            _map_overlay[0] = add_overlay_points(pts, symbol='star')
            stat_lbl.setText(f"Sent {len(pts)} event(s) to map.")
        except Exception as exc:
            print(f"  [BULLETIN] send to map: {exc}")

    map_btn.clicked.connect(_send_to_map)

    def _clear_map_overlay():
        if _map_overlay[0] is not None:
            try:
                from .map_dialog import remove_preview_marker
                remove_preview_marker(_map_overlay[0])
            except Exception as exc:
                print(f"  [BULLETIN] overlay cleanup: {exc}")
            _map_overlay[0] = None

    dlg.finished.connect(lambda _r: _clear_map_overlay())

    # ── Search callback ───────────────────────────────────────────────────
    def _search():
        from obspy import UTCDateTime
        from ..datasources.fdsn_client import make_fdsn_client as Client

        try:
            t0 = UTCDateTime(t0_e.text().strip())
            t1 = UTCDateTime(t1_e.text().strip())
            mmin = float(mag_min_e.text())
            mmax = float(mag_max_e.text())
        except Exception as exc:
            stat_lbl.setText(f"Parameter error: {exc}")
            return

        # Warn if search exceeds 1 day
        if t1 - t0 > 86400:
            from PySide6.QtWidgets import QMessageBox
            days = (t1 - t0) / 86400
            ret = QMessageBox.warning(dlg, "Large Search Window",
                f"Search window is {days:.1f} days. Large queries may be slow.\n\n"
                f"Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                return

        server = "ISC" if server_combo.currentText() == "ISC" else "USGS"
        kwargs = dict(
            starttime=t0, endtime=t1,
            minmagnitude=mmin, maxmagnitude=mmax,
            includeallmagnitudes=True,
        )
        # ComCat rejects includearrivals on searches — NEIC phases are
        # fetched per event at import time from the phase-data product.
        if server == "ISC":
            kwargs['includearrivals'] = True

        # Spatial filter
        _lat = lat_e.text().strip()
        _lon = lon_e.text().strip()
        _rad = rad_e.text().strip()
        if _lat and _lon and _rad:
            try:
                kwargs['latitude'] = float(_lat)
                kwargs['longitude'] = float(_lon)
                kwargs['maxradius'] = float(_rad)
            except ValueError:
                pass

        # Contributor (ISC-only concept)
        contrib = contrib_combo.currentText()
        if server == "ISC" and contrib != "Any":
            kwargs['contributor'] = contrib

        stat_lbl.setText(f"Querying {server}…")
        search_btn.setEnabled(False)
        _busy(True)
        _catalog_src[0] = "NEIC" if server == "USGS" else "ISC"

        def _worker():
            s = _sigs_ref()
            try:
                client = Client(server, timeout=60)
                cat = client.get_events(**kwargs)
                # Deliver to GUI thread via a lambda on psd_done (reuse signal)
                if s:
                    s.psd_done.emit({"_bulletin_catalog": cat})
            except Exception as exc:
                msg = str(exc)
                # ISC's fdsnws sometimes answers HTTP 200 with an HTML
                # "server busy" page or a truncated body; ObsPy's QuakeML
                # reader then fails with a cryptic etree parse error.
                if server == "ISC" and ("etree" in msg
                                        or "Could not parse" in msg):
                    msg = ("ISC returned a non-QuakeML response (server "
                           "busy or rate-limited) — try the search again.")
                if s:
                    s.psd_done.emit({"_bulletin_error": msg})

        threading.Thread(target=_worker, daemon=True).start()

    def _on_result(payload):
        if "_bulletin_error" in payload:
            stat_lbl.setText(f"Error: {payload['_bulletin_error']}")
            search_btn.setEnabled(True)
            _busy(False)
            return
        if "_bulletin_catalog" not in payload:
            return   # not our signal

        cat = payload["_bulletin_catalog"]
        search_btn.setEnabled(True)
        _busy(False)

        tbl.setRowCount(0)
        if not cat or len(cat) == 0:
            stat_lbl.setText("No events found.")
            import_btn.setEnabled(False)
            fetch_btn.setEnabled(False)
            map_btn.setEnabled(False)
            return

        # ── Client-side magnitude filter ─────────────────────────────────
        try:
            mmin = float(mag_min_e.text())
        except ValueError:
            mmin = -999.0
        try:
            mmax = float(mag_max_e.text())
        except ValueError:
            mmax = 999.0

        # Keep an event when ANY of its magnitudes is in range.  Multi-
        # contributor ISC events often carry a small preferred mag (e.g.
        # the IDC prime's mb 5.2 on an Mw 7.8) — testing only preferred/
        # first silently dropped the main event while its single-agency
        # duplicates (with no focal mechanisms) survived.
        filtered = []
        _disp_mag = {}   # id(ev) → magnitude object to display
        for ev in cat:
            in_range = [m for m in ev.magnitudes
                        if m.mag is not None and mmin <= m.mag <= mmax]
            if not in_range:
                continue
            pm = ev.preferred_magnitude()
            if pm is not None and pm.mag is not None and mmin <= pm.mag <= mmax:
                _disp_mag[id(ev)] = pm
            else:
                _disp_mag[id(ev)] = max(in_range, key=lambda m: m.mag)
            filtered.append(ev)

        _catalog[0] = cat.__class__(events=filtered) if filtered else cat.__class__()

        if not filtered:
            stat_lbl.setText(f"{len(cat)} event(s) returned, 0 within mag range.")
            import_btn.setEnabled(False)
            fetch_btn.setEnabled(False)
            map_btn.setEnabled(False)
            return

        tbl.setRowCount(len(filtered))
        for row_idx, ev in enumerate(filtered):
            orig = ev.preferred_origin() or (ev.origins[0] if ev.origins else None)
            mag = _disp_mag.get(id(ev))

            # Checkbox
            cb = QTableWidgetItem()
            cb.setFlags(cb.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            cb.setCheckState(Qt.CheckState.Checked)
            tbl.setItem(row_idx, 0, cb)

            if orig:
                t_str = str(orig.time)[:19] if orig.time else ""
                tbl.setItem(row_idx, 1, QTableWidgetItem(t_str))
                tbl.setItem(row_idx, 2, QTableWidgetItem(
                    f"{orig.latitude:.3f}" if orig.latitude is not None else ""))
                tbl.setItem(row_idx, 3, QTableWidgetItem(
                    f"{orig.longitude:.3f}" if orig.longitude is not None else ""))
                dep = orig.depth / 1000.0 if orig.depth is not None else -1
                tbl.setItem(row_idx, 4, QTableWidgetItem(
                    f"{dep:.1f}" if dep >= 0 else ""))
                n_arr = len(orig.arrivals) if hasattr(orig, 'arrivals') else 0
                if _catalog_src[0] == "NEIC" and n_arr == 0:
                    # NEIC arrivals are fetched per-event at import time
                    tbl.setItem(row_idx, 8, QTableWidgetItem("?"))
                else:
                    tbl.setItem(row_idx, 8, QTableWidgetItem(str(n_arr)))

            if mag:
                tbl.setItem(row_idx, 5, QTableWidgetItem(
                    f"{mag.mag:.1f}" if mag.mag is not None else ""))
                tbl.setItem(row_idx, 6, QTableWidgetItem(
                    mag.magnitude_type or ""))
            else:
                tbl.setItem(row_idx, 5, QTableWidgetItem(""))
                tbl.setItem(row_idx, 6, QTableWidgetItem(""))

            # Author
            author = ""
            if orig and orig.creation_info:
                author = orig.creation_info.agency_id or orig.creation_info.author or ""
            tbl.setItem(row_idx, 7, QTableWidgetItem(author))

        n_total = len(cat)
        n_shown = len(filtered)
        if n_total != n_shown:
            stat_lbl.setText(f"{n_shown} of {n_total} event(s) within mag range.")
        else:
            stat_lbl.setText(f"{n_shown} event(s) found.")
        import_btn.setEnabled(True)
        fetch_btn.setEnabled(True)
        map_btn.setEnabled(True)

    s = _sigs_ref()
    if s:
        from ..signals import connect_until_closed
        connect_until_closed(dlg, s.psd_done, _on_result)

    search_btn.clicked.connect(_search)

    # ── Select all/none ───────────────────────────────────────────────────
    def _set_checks(val):
        for i in range(tbl.rowCount()):
            tbl.item(i, 0).setCheckState(val)
    sel_all_btn.clicked.connect(lambda: _set_checks(Qt.CheckState.Checked))
    sel_none_btn.clicked.connect(lambda: _set_checks(Qt.CheckState.Unchecked))

    # ── Import callback ───────────────────────────────────────────────────
    def _import(fetch_waveforms=False):
        cat = _catalog[0]
        if cat is None:
            return
        db = _st._db[0]
        if db is None:
            stat_lbl.setText("Open or create a project first.")
            return

        n_imported = 0
        _last_orid = None
        _imported_orids = []
        _busy(True)

        # Honor the Max spinner HERE, not just at the download stage —
        # otherwise every checked row is phase-fetched and imported and
        # the events beyond the cap linger in the DB un-gated.
        _cap = int(cap_spin.value())
        checked = [ri for ri in range(tbl.rowCount())
                   if tbl.item(ri, 0).checkState() == Qt.CheckState.Checked
                   and ri < len(cat)]
        if len(checked) > _cap:
            print(f"[bulletin] Max {_cap}: importing first {_cap} of "
                  f"{len(checked)} checked event(s)")
            stat_lbl.setText(
                f"Max {_cap}: importing first {_cap} of "
                f"{len(checked)} checked event(s).")
            checked = checked[:_cap]

        # NEIC search results carry no picks — the phase-data product
        # QuakeML must be fetched per event (USGS detail feed is per
        # event ID).  Prefetch them CONCURRENTLY instead of one blocking
        # request per event inside the import loop.
        _phase_ev = {}
        _need = [(ri, cat[ri]) for ri in checked
                 if _catalog_src[0] == "NEIC" and not cat[ri].picks]
        if _need:
            import re as _re
            import json as _json
            import urllib.request as _url
            from concurrent.futures import ThreadPoolExecutor, as_completed
            from PySide6.QtWidgets import QApplication

            def _fetch_phase(ri, ev):
                m = _re.search(r'eventid=([^&]+)', str(ev.resource_id))
                if not m:
                    return ri, None
                eid = m.group(1)
                det = _json.load(_url.urlopen(
                    "https://earthquake.usgs.gov/earthquakes/"
                    f"feed/v1.0/detail/{eid}.geojson", timeout=60))
                prods = det.get('properties', {}).get('products', {})
                pd = prods.get('phase-data')
                if not pd:
                    return ri, None
                qurl = pd[0]['contents']['quakeml.xml']['url']
                from obspy import read_events
                full = read_events(qurl)
                return ri, (full[0] if len(full) else None)

            stat_lbl.setText(
                f"Fetching phase data for {len(_need)} event(s)…")
            QApplication.processEvents()
            _done = 0
            with ThreadPoolExecutor(max_workers=6) as _ex:
                futs = [_ex.submit(_fetch_phase, ri, ev)
                        for ri, ev in _need]
                for fu in as_completed(futs):
                    try:
                        ri, full = fu.result()
                        if full is not None:
                            _phase_ev[ri] = full
                    except Exception as e:
                        print(f"[bulletin] NEIC phase-data fetch "
                              f"failed: {e}")
                    _done += 1
                    if _done % 5 == 0 or _done == len(futs):
                        stat_lbl.setText(
                            f"Fetching phase data… {_done}/{len(futs)}")
                        QApplication.processEvents()

        db.defer_regions = True    # Flinn-Engdahl regions: once after the batch
        try:
            for row_idx in checked:
                ev = _phase_ev.get(row_idx, cat[row_idx])

                orig = ev.preferred_origin() or (ev.origins[0] if ev.origins else None)
                if orig is None:
                    continue

                # Build pick lookup: resource_id → pick object
                _pick_by_id = {}
                for pk in ev.picks:
                    _pick_by_id[str(pk.resource_id)] = pk

                # Origin dict
                dep_km = orig.depth / 1000.0 if orig.depth is not None else 0.0
                o_time = float(orig.time) if orig.time else 0.0

                # Auth: use the reporting agency from the origin's creation
                # info (e.g. GFZ, IDC via ISC contributor search) rather than
                # the catalog host, so bulletins remain distinguishable.
                _src_auth = _catalog_src[0]
                try:
                    ci = orig.creation_info
                    if ci and (ci.agency_id or ci.author):
                        _src_auth = str(ci.agency_id or ci.author)[:15]
                except Exception:
                    pass

                # Extract magnitudes
                mb = ms = ml = -999.0
                netmag_rows = []
                for mag in ev.magnitudes:
                    if mag.mag is None:
                        continue
                    mtype = (mag.magnitude_type or "").lower()
                    nm = {
                        'magtype': mag.magnitude_type or '?',
                        'magnitude': float(mag.mag),
                        'uncertainty': float(mag.mag_errors.uncertainty)
                            if mag.mag_errors and mag.mag_errors.uncertainty else -999.0,
                        'nsta': int(mag.station_count) if mag.station_count else -1,
                        'auth': (str(mag.creation_info.agency_id or
                                     mag.creation_info.author)[:15]
                                 if mag.creation_info and
                                    (mag.creation_info.agency_id or
                                     mag.creation_info.author)
                                 else _src_auth),
                        'net': '-',
                    }
                    netmag_rows.append(nm)
                    if 'mb' in mtype and mb == -999.0:
                        mb = float(mag.mag)
                    elif 'ms' in mtype and ms == -999.0:
                        ms = float(mag.mag)
                    elif 'ml' in mtype and ml == -999.0:
                        ml = float(mag.mag)

                origin_dict = {
                    'lat': float(orig.latitude) if orig.latitude is not None else 0.0,
                    'lon': float(orig.longitude) if orig.longitude is not None else 0.0,
                    'depth': dep_km,
                    'time': o_time,
                    'auth': _src_auth,
                    'etype': '-',
                    'mb': mb, 'ms': ms, 'ml': ml,
                    'nass': len(orig.arrivals) if hasattr(orig, 'arrivals') else 0,
                    'ndef': len(orig.arrivals) if hasattr(orig, 'arrivals') else 0,
                }

                # Build arrival + assoc rows from picks/arrivals
                arrival_rows = []
                assoc_rows = []
                _seen_sta_phase = set()
                _net_stas = set()   # (net, sta) for site-metadata fetch

                if hasattr(orig, 'arrivals'):
                    for arr_idx, arr in enumerate(orig.arrivals):
                        # Find the matching pick
                        pk = _pick_by_id.get(str(arr.pick_id))
                        if pk is None:
                            continue

                        sta = pk.waveform_id.station_code or ''
                        net = pk.waveform_id.network_code or ''
                        chan = pk.waveform_id.channel_code or '-'
                        loc = (pk.waveform_id.location_code or '').strip()
                        if loc in ('', '--'):
                            loc = ''
                        # Co-located sensors: the location rides in the
                        # chan (BHZ00) so the pick lands on its own lane
                        if loc and chan != '-':
                            from ..datasources.wfdisc_source import pack_chan_loc
                            chan = pack_chan_loc(chan, loc)
                        phase = arr.phase or pk.phase_hint or '?'

                        # Deduplicate: one arrival per (sta, loc, phase)
                        _key = (sta, loc, phase)
                        if _key in _seen_sta_phase:
                            continue
                        _seen_sta_phase.add(_key)
                        _net_stas.add((net, sta))

                        pick_time = float(pk.time) if pk.time else o_time
                        jdate = int(pk.time.strftime('%Y%j')) if pk.time else -1

                        arrival_rows.append({
                            'sta': sta, 'chan': chan,
                            'time': pick_time,
                            'jdate': jdate,
                            'iphase': phase,
                            'deltim': -1.0,
                            # QuakeML Arrival.azimuth is the event-to-station
                            # azimuth (a computed geometry value, CSS assoc.esaz),
                            # NOT an observation.  CSS arrival.azimuth is the
                            # OBSERVED back-azimuth at the station, which QuakeML
                            # carries on the Pick (backazimuth) when it was
                            # actually measured.  Storing Arrival.azimuth here fed
                            # computed bearings into the locator as if measured.
                            'azimuth': (float(pk.backazimuth)
                                        if getattr(pk, 'backazimuth', None) is not None
                                        else -1.0),
                            'delaz': (float(pk.backazimuth_errors.uncertainty)
                                      if getattr(pk, 'backazimuth', None) is not None
                                      and getattr(pk, 'backazimuth_errors', None) is not None
                                      and pk.backazimuth_errors.uncertainty is not None
                                      else -1.0),
                            'auth': (str(pk.creation_info.agency_id or
                                         pk.creation_info.author)[:15]
                                     if pk.creation_info and
                                        (pk.creation_info.agency_id or
                                         pk.creation_info.author)
                                     else _src_auth),
                        })
                        assoc_rows.append({
                            '_arr_idx': len(arrival_rows) - 1,
                            'phase': phase,
                            'sta': sta,
                            'delta': float(arr.distance) if arr.distance is not None else -1.0,
                            # Arrival.azimuth = azimuth of the station as seen
                            # from the epicenter → esaz (event-to-station).
                            'seaz': -1.0,
                            'esaz': float(arr.azimuth) if arr.azimuth is not None else -1.0,
                            'timeres': float(arr.time_residual) if arr.time_residual is not None else -999.0,
                        })

                try:
                    orid = db.import_bulletin_event(
                        origin_dict, arrival_rows, assoc_rows, netmag_rows)
                    _last_orid = orid
                    _imported_orids.append(orid)
                    n_imported += 1

                    # Record arrival stations for the deferred site-metadata
                    # fetch — coordinates are fetched AFTER the loaded-stations
                    # gate / cart pruning so the site table only gains rows for
                    # stations whose arrivals were actually kept.
                    if _net_stas:
                        _orid_net_stas[int(orid)] = (o_time, set(_net_stas))

                    # Extract and save focal mechanisms if available.  Always
                    # cache in session state so the mechanisms tab works
                    # without a project; the JSON file is written when a
                    # project is open (and backfilled on project save).
                    try:
                        from ..analysis.focal import import_focal_from_obspy
                        fm_entries = import_focal_from_obspy(ev, orid)
                        if fm_entries:
                            from ..analysis.focal import add_mechanisms
                            _mechs = _st.state.setdefault("focal_mechanisms", [])
                            _mechs[:] = [m for m in _mechs
                                         if m.get("orid") != orid
                                         or m.get("method") == "first-motion"]
                            add_mechanisms(fm_entries)
                            print(f"  [BULLETIN] {len(fm_entries)} mechanism(s) "
                                  f"for ORID:{orid}")
                            # Written to focal_mechanisms.json by Save Project
                            # (session state is flushed there), not now.
                            proj = _st._project[0]
                            if proj is not None:
                                proj.dirty = True
                    except Exception as _fme:
                        print(f"  event mechanism import: {_fme}")

                except Exception as exc:
                    print(f"  bulletin import failed: {exc}")
        finally:
            db.defer_regions = False   # always — a stuck flag would stop region
                                       # filling for the rest of the session
        if n_imported > 0:
            db.fill_regions()

        # Refresh event bar and state
        if n_imported > 0:
            if _last_orid is not None:
                from ..actions import set_event
                # Load the last imported event
                o = origin_dict
                set_event(
                    lat=o['lat'], lon=o['lon'],
                    time=o['time'], depth=o['depth'],
                    orid=_last_orid,
                )
            bar = _st._event_bar[0]
            if bar:
                bar.refresh()

        stat_lbl.setText(f"Imported {n_imported} event(s).")

        if _imported_orids:
            # Both buttons go through the availability cart so the analyst
            # gates which stations' arrivals are kept; download=False stops
            # after the arrival pruning (no waveform fetch).
            _download_waveforms(_imported_orids,
                                download=fetch_waveforms)  # keeps busy_bar
        else:
            _busy(False)

    _dl_mode = [True]   # True → fetch waveforms after the cart; False → prune only
    _restrict_stas = [None]   # set of loaded stations when "Loaded only" chosen
    _orid_net_stas = {}   # orid → (event epoch, {(net, sta)}) for site fetch

    def _fetch_sites_for_kept(orids):
        """Fetch IRIS coordinates only for arrival stations that survived
        the gate/cart pruning — arrivals are unusable in the locator
        without a site row, even when waveforms are unavailable."""
        db = _st._db[0]
        if db is None:
            return
        from ..analysis.metadata import fetch_missing_sites
        for orid in orids:
            epoch, net_stas = _orid_net_stas.pop(int(orid), (None, None))
            if not net_stas:
                continue
            try:
                kept = {str(a.get('sta', '')).strip()
                        for a in db.get_associated_picks(int(orid))}
            except Exception:
                continue
            wanted = {(n, s) for (n, s) in net_stas if s in kept}
            if not wanted:
                continue
            try:
                stat_lbl.setText("Fetching station coordinates from IRIS…")
                from PySide6.QtWidgets import QApplication
                QApplication.processEvents()
                n_sites = fetch_missing_sites(db, wanted, epoch=epoch)
                if n_sites:
                    print(f"  bulletin import: {n_sites} site row(s) "
                          f"added for orid={orid}")
            except Exception as _se:
                print(f"  bulletin import: site fetch failed: {_se}")

    def _drop_orphan(orid, notify=True):
        _orid_net_stas.pop(int(orid), None)
        if _st._db[0] is not None:
            try:
                from ..dialogs.metadata_dialog import _cascade_delete_by_orid
                _cascade_delete_by_orid(orid, notify=notify)
            except Exception:
                pass

    def _prune_unselected_arrivals(orid, keep_stas, notify=True):
        """Keep only arrivals whose station is in keep_stas; prune the
        rest of the imported bulletin (assoc row for this orid, then the
        arrival itself if no other origin still references it).

        notify=False suppresses the arrivals_changed signal so callers
        pruning many events in a loop can emit it ONCE at the end
        (each emit triggers a full arrival/origin table re-read)."""
        db = _st._db[0]
        if db is None:
            return
        orid = int(orid)
        try:
            assocs = db.get_associated_picks(orid)
        except Exception:
            return
        drop = sorted({int(a['arid']) for a in assocs
                       if a.get('arid') is not None
                       and str(a.get('sta', '')).strip() not in keep_stas})
        if not drop:
            return
        try:
            # Unassociate, delete arrivals no other origin uses (with their
            # amplitude / stamag / assoc / detection rows), fix nass/ndef
            n_kept = db.prune_origin_arrivals(orid, drop)
            print(f"  bulletin DL: ORID:{orid} — pruned {len(drop)} "
                  f"arrival(s) for unselected stations, kept {n_kept}")
            if notify:
                _sigs = _sigs_ref()
                if _sigs:
                    _sigs.arrivals_changed.emit()
        except Exception as exc:
            print(f"  bulletin prune ORID:{orid}: {exc}")

    def _download_waveforms(only_orids=None, download=True):
        """Availability cart + optional waveform download for imported events.

        only_orids: if provided, only handle these orids (the ones just
                    imported).  Prevents re-downloading events that
                    already have waveforms loaded.
        download:   False = Bulletin Only — run the same availability cart
                    and arrival pruning, but skip the waveform fetch.

        Cap: the Max spinner (default 20 events).  Flow per event:
          1. background metadata query (get_stations level=channel) for
             ALL pick/assoc stations — no waveform download
          2. availability dialog: user checks the channels to keep
             (defaults: seismic fast-band verticals; non-seismic fast bands);
             arrivals for unselected stations are pruned from the bulletin
          3. (download=True only) background bulk download of exactly the
             checked channels, then per-event confirmation reporting any
             empty channels.
        """
        _dl_mode[0] = bool(download)
        db = _st._db[0]
        if db is None:
            stat_lbl.setText("No project DB open.")
            _busy(False)
            return

        _ev_orids = []
        origins = db.get_origins()
        for orig in origins:
            orid = int(orig.get('orid', -1))
            if only_orids is not None and orid not in only_orids:
                continue
            assocs = db.get_associated_picks(orid)
            if assocs:
                _ev_orids.append((orid, orig, assocs))
        _ev_orids = _ev_orids[:int(cap_spin.value())]

        if not _ev_orids:
            stat_lbl.setText("No events with arrivals to download.")
            _busy(False)
            return

        # ── Loaded-stations gate ──────────────────────────────────────────
        # When traces are already on the canvas (e.g. pulling a second
        # agency's origin for the same event), offer to keep only arrivals
        # for the loaded stations instead of shopping the full bulletin.
        _restrict_stas[0] = None
        loaded_stas = {str(tr.stats.station).strip()
                       for tr in (_st.state.get("unique_traces") or [])
                       if str(tr.stats.station).strip()}
        if loaded_stas:
            from PySide6.QtWidgets import QMessageBox
            gate = QMessageBox(dlg)
            gate.setIcon(QMessageBox.Icon.Question)
            gate.setWindowTitle("Arrival Import Scope")
            gate.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            gate.setText(
                f"{len(loaded_stas)} station(s) are loaded on the canvas.\n\n"
                f"Keep only the imported bulletin arrivals for those "
                f"stations{'' if download else ' (no waveform download)'}, "
                f"or choose stations from the full availability list?")
            b_loaded = gate.addButton("Loaded stations only",
                                      QMessageBox.ButtonRole.AcceptRole)
            gate.addButton("Choose stations…",
                           QMessageBox.ButtonRole.ActionRole)
            b_cancel = gate.addButton("Cancel",
                                      QMessageBox.ButtonRole.RejectRole)
            gate.setDefaultButton(b_loaded)
            gate.exec()
            clicked = gate.clickedButton()
            if clicked is b_cancel:
                for orid, _o, _a in _ev_orids:
                    _drop_orphan(orid, notify=False)
                _s = _sigs_ref()
                if _s:
                    _s.arrivals_changed.emit()
                stat_lbl.setText("Bulletin import cancelled.")
                _busy(False)
                fetch_btn.setEnabled(True)
                import_btn.setEnabled(True)
                return
            if clicked is b_loaded:
                for orid, _o, _a in _ev_orids:
                    _prune_unselected_arrivals(orid, loaded_stas,
                                               notify=False)
                _s = _sigs_ref()
                if _s:
                    _s.arrivals_changed.emit()
                _fetch_sites_for_kept([o for o, _, _ in _ev_orids])
                if not download:
                    stat_lbl.setText(
                        "Bulletin imported — arrivals kept for loaded "
                        "stations only.")
                    _busy(False)
                    fetch_btn.setEnabled(True)
                    import_btn.setEnabled(True)
                    return
                # Download flow continues, restricted to loaded stations
                _restrict_stas[0] = loaded_stas

        stat_lbl.setText(
            f"Querying channel availability for {len(_ev_orids)} event(s)…")
        fetch_btn.setEnabled(False)
        import_btn.setEnabled(False)
        _busy(True)

        # Net/Sta pre-query filters (read on the GUI thread, used in the
        # worker).  '*' / blank = no restriction.
        _net_flt = net_edit.text().strip() or '*'
        _sta_flt = sta_edit.text().strip() or '*'
        _sta_pats = [p.strip().upper() for p in _sta_flt.split(',')
                     if p.strip() and p.strip() != '*']
        # Station distance ring (degrees → km); 0 = no limit.
        _dist_lo_km = float(dist_lo_spin.value()) * 111.19
        _dist_hi_km = float(dist_hi_spin.value()) * 111.19

        def _avail_worker():
            """Phase 1: query channel metadata only (no waveform download)."""
            import fnmatch as _fn
            from obspy import UTCDateTime as _UTC
            from ..datasources.fdsn_client import make_fdsn_client as _Client
            _sigs = _sigs_ref()

            # Per-event availability: [(orid, orig, rows)]
            avail = []

            # ── Pass 1: per-event station lists + global time span ────
            # Metadata used to be fetched with up to three get_stations
            # calls PER EVENT — for a several-hundred-event bulletin
            # that is 15–20 min of HTTP round-trips.  Channel metadata
            # only varies by epoch, so fetch ONCE across the whole
            # catalog span and filter per event locally (_ep_ok).
            _ev_meta = []
            _all_stas = set()
            _t_lo = None
            _t_hi = None
            for orid, orig, assocs in _ev_orids:
                o_time = float(orig.get('time', 0))
                if o_time == 0:
                    _ev_meta.append(None)
                    continue

                # station → shortest distance (deg), picked phases, pick count
                _sta_dist = {}
                _sta_phases = {}
                _sta_npick = {}
                for a in assocs:
                    sta = str(a.get('sta', '')).strip()
                    if not sta:
                        continue
                    delta = float(a.get('delta', 999))
                    if sta not in _sta_dist or delta < _sta_dist[sta]:
                        _sta_dist[sta] = delta
                    ph = str(a.get('phase', '')).strip()
                    if ph:
                        _sta_phases.setdefault(sta, set()).add(ph)
                    _sta_npick[sta] = _sta_npick.get(sta, 0) + 1
                stations = sorted(_sta_dist, key=lambda s: _sta_dist[s])
                if _restrict_stas[0] is not None:
                    stations = [s for s in stations
                                if s in _restrict_stas[0]]
                if _sta_pats:
                    stations = [s for s in stations
                                if any(_fn.fnmatch(s.upper(), p)
                                       for p in _sta_pats)]

                t0 = _UTC(o_time) - int(pre_spin.value() * 60)
                t1 = _UTC(o_time) + int(post_spin.value() * 60)
                _all_stas.update(stations)
                if _t_lo is None or t0 < _t_lo:
                    _t_lo = t0
                if _t_hi is None or t1 > _t_hi:
                    _t_hi = t1
                _ev_meta.append((_sta_dist, _sta_phases, _sta_npick,
                                 stations, t0, t1))

            def _ep_ok(ch, t0, t1):
                """Channel epoch overlaps the event window."""
                return ((ch.start_date is None or ch.start_date <= t1)
                        and (ch.end_date is None or ch.end_date >= t0))

            client = _Client("EARTHSCOPE", timeout=120)
            _SCHUNK = 200   # station codes per URL

            # ── Bulk fetch: pick-station metadata ─────────────────────
            # With an explicit Sta filter the filter patterns are shopped
            # for EVERY event, picks or not — single-station correlation
            # work needs the target station even when the bulletin has
            # no arrival for it (the pick lists are often incomplete).
            # FDSN accepts wildcards in station=, so pass the patterns.
            _shop_flt = bool(_sta_pats) and _restrict_stas[0] is None
            inv_main = None
            if (_all_stas or _shop_flt) and _t_lo is not None:
                if _sigs:
                    try:
                        _sigs.status.emit(
                            f"Bulletin availability: fetching metadata "
                            f"for {len(_all_stas)} station(s), "
                            f"{len(_ev_orids)} event(s)…")
                    except Exception:
                        pass
                _codes = sorted(_all_stas | set(_sta_pats)
                                if _shop_flt else _all_stas)
                for si in range(0, len(_codes), _SCHUNK):
                    try:
                        inv = client.get_stations(
                            network=_net_flt,
                            station=','.join(_codes[si:si + _SCHUNK]),
                            starttime=_t_lo, endtime=_t_hi,
                            level='channel')
                    except Exception as exc:
                        print(f"  bulletin availability (bulk): {exc}")
                        continue
                    inv_main = inv if inv_main is None else inv_main + inv

            # ── Bulk fetch: infrasound supplement + co-located ────────
            # Skipped in loaded-stations-only mode — the supplement
            # adds global stations, contrary to the restriction.
            inv_inf = None
            inv_co = None
            if _restrict_stas[0] is None and _t_lo is not None:
                try:
                    inv_inf = client.get_stations(
                        network=_net_flt, station=_sta_flt,
                        channel='?DF', starttime=_t_lo, endtime=_t_hi,
                        level='channel')
                except Exception as exc:
                    # FDSNNoDataException when none exist — fine
                    print(f"  infrasound supplement (bulk): {exc}")
                if inv_inf is not None:
                    _codes = sorted({sta_o.code for net in inv_inf
                                     for sta_o in net})
                    for si in range(0, len(_codes), _SCHUNK):
                        try:
                            inv_s = client.get_stations(
                                network=_net_flt,
                                station=','.join(
                                    _codes[si:si + _SCHUNK]),
                                starttime=_t_lo, endtime=_t_hi,
                                level='channel')
                        except Exception as exc:
                            print(f"  supplement co-located chunk: {exc}")
                            continue
                        inv_co = (inv_s if inv_co is None
                                  else inv_co + inv_s)

            # ── Pass 2: per-event rows from cached metadata (local) ───
            # Catalog-union station set: every event's rows offer every
            # pick station in the CATALOG (epoch-checked per event), not
            # just this event's picks.  Apply-to-all matches against
            # rows — pick-gated rows made a 121-event import match 0
            # channels for 120 events (the selected stations had picks
            # only on the first event).
            _sta_union = set()
            for _m in _ev_meta:
                if _m is not None:
                    _sta_union.update(_m[3])
            for ev_idx, (orid, orig, assocs) in enumerate(_ev_orids):
                meta = _ev_meta[ev_idx]
                if meta is None:
                    avail.append((orid, orig, []))
                    continue
                (_sta_dist, _sta_phases, _sta_npick,
                 stations, t0, t1) = meta

                if not stations and not _shop_flt:
                    avail.append((orid, orig, []))
                    continue
                _sta_set = set(stations)
                _e_lat = float(orig.get('lat', 0))
                _e_lon = float(orig.get('lon', 0))

                rows = []
                _seen = set()
                for net in (inv_main or ()):
                    for sta_o in net:
                        if sta_o.code in _sta_set:
                            _deg = _sta_dist[sta_o.code]
                        elif (sta_o.code in _sta_union
                              or (_shop_flt
                                  and sta_o.code not in _sta_dist
                                  and any(_fn.fnmatch(sta_o.code.upper(), p)
                                          for p in _sta_pats))):
                            # Catalog-union station (picked on another
                            # event) or Sta-filter shop-in: no pick for
                            # THIS event, offered anyway (npick=0).
                            if _e_lat or _e_lon:
                                from obspy.geodetics import \
                                    locations2degrees as _l2d
                                _deg = _l2d(_e_lat, _e_lon,
                                            sta_o.latitude,
                                            sta_o.longitude)
                            else:
                                _deg = 999.0
                        else:
                            continue
                        for ch in sta_o:
                            if not _ep_ok(ch, t0, t1):
                                continue
                            key = (net.code, sta_o.code,
                                   ch.location_code or '', ch.code)
                            if key in _seen:
                                continue  # duplicate channel epoch
                            _seen.add(key)
                            rows.append({
                                'net': net.code,
                                'netname': net.description or '',
                                'sta': sta_o.code,
                                'loc': ch.location_code or '',
                                'chan': ch.code,
                                'dist_km': (_deg * 111.19
                                            if _deg < 999 else -1.0),
                                'phases': sorted(
                                    _sta_phases.get(sta_o.code, ())),
                                'npick': _sta_npick.get(sta_o.code, 0),
                                'srate': float(ch.sample_rate or 0.0),
                                'stla': sta_o.latitude,
                                'stlo': sta_o.longitude,
                            })

                # Supplement: ALL infrasound channels regardless of picks.
                # ISC arrivals are seismic, so infrasound stations never
                # appear in the assoc list (e.g. Beirut 2020).  npick=0, so
                # the Picks≥N default hides them until it is spun down.
                _ev_lat = float(orig.get('lat', 0))
                _ev_lon = float(orig.get('lon', 0))
                if (_ev_lat or _ev_lon) and inv_inf is not None:
                    try:
                        from obspy.geodetics import locations2degrees as _l2d
                        # No distance cap — explosion infrasound is detected
                        # globally; the dialog's Dist filter trims the list.
                        # (net, sta) → distance deg for stations that came
                        # in ONLY via the infrasound supplement (no picks):
                        # their co-located seismic channels are added below.
                        _supp_sta = {}
                        for net in inv_inf:
                            for sta_o in net:
                                _chs = [ch for ch in sta_o
                                        if _ep_ok(ch, t0, t1)]
                                if not _chs:
                                    continue
                                _deg = _l2d(_ev_lat, _ev_lon,
                                            sta_o.latitude,
                                            sta_o.longitude)
                                if sta_o.code not in _sta_dist:
                                    _supp_sta[(net.code, sta_o.code)] = _deg
                                for ch in _chs:
                                    key = (net.code, sta_o.code,
                                           ch.location_code or '', ch.code)
                                    if key in _seen:
                                        continue
                                    _seen.add(key)
                                    rows.append({
                                        'net': net.code,
                                        'netname': net.description or '',
                                        'sta': sta_o.code,
                                        'loc': ch.location_code or '',
                                        'chan': ch.code,
                                        'dist_km': _deg * 111.19,
                                        'phases': [],
                                        'npick': 0,
                                        'srate': float(ch.sample_rate or 0.0),
                                        'stla': sta_o.latitude,
                                        'stlo': sta_o.longitude,
                                    })
                        # Co-located channels (seismic etc.) at supplement
                        # stations — e.g. TA/AK/N4 sites carry both BDF and
                        # BHZ/HHZ but have no ISC picks, so without this
                        # they'd show up infrasound-only.
                        for net in (inv_co or ()):
                            for sta_o in net:
                                _deg = _supp_sta.get(
                                    (net.code, sta_o.code))
                                if _deg is None:
                                    continue  # same code, other net
                                for ch in sta_o:
                                    if not _ep_ok(ch, t0, t1):
                                        continue
                                    key = (net.code, sta_o.code,
                                           ch.location_code or '',
                                           ch.code)
                                    if key in _seen:
                                        continue
                                    _seen.add(key)
                                    rows.append({
                                        'net': net.code,
                                        'netname':
                                            net.description or '',
                                        'sta': sta_o.code,
                                        'loc': ch.location_code or '',
                                        'chan': ch.code,
                                        'dist_km': _deg * 111.19,
                                        'phases': [],
                                        'npick': 0,
                                        'srate': float(
                                            ch.sample_rate or 0.0),
                                        'stla': sta_o.latitude,
                                        'stlo': sta_o.longitude,
                                    })
                    except Exception as exc:
                        print(f"  infrasound supplement ORID {orid}: {exc}")

                # Station distance ring (toolbar Dist ≥/≤, degrees): drop
                # rows outside the ring BEFORE the cart is built so the
                # analyst never shops a global list.  Rows with unknown
                # distance (dist_km < 0, picked station without coords)
                # are kept — never silently lose a picked station.
                if _dist_lo_km > 0 or _dist_hi_km > 0:
                    _n_all = len(rows)
                    rows = [r for r in rows
                            if r['dist_km'] < 0
                            or ((_dist_lo_km <= 0
                                 or r['dist_km'] >= _dist_lo_km)
                                and (_dist_hi_km <= 0
                                     or r['dist_km'] <= _dist_hi_km))]
                    print(f"[FDSN] bulletin cart ORID {orid}: distance "
                          f"ring kept {len(rows)}/{_n_all} channel(s)")

                rows.sort(key=lambda r: (
                    r['dist_km'] if r['dist_km'] >= 0 else 1e9,
                    r['sta'], r['chan'], r['loc']))
                avail.append((orid, orig, rows))

            # ── Pass 3: actual-waveform availability (MUSTANG) ─────────
            # Stamp avail_pct into every row for the cart's "Avail %"
            # column.  On failure the GUI falls back to metadata-epoch
            # coverage (rows left unstamped).
            try:
                _events = [(rws, m[4], m[5]) for (_o, _og, rws), m
                           in zip(avail, _ev_meta) if m is not None]
                _pcts = _mustang_avail_pcts(
                    _events,
                    status=(_sigs.status.emit if _sigs else None))
                if _pcts is not None:
                    for _o, _og, rws in avail:
                        for _r in rws:
                            _r['avail_pct'] = _pcts.get(
                                (_r['net'], _r['sta'], _r['loc'],
                                 _r['chan']), 0.0)
            except Exception as exc:
                print(f"  MUSTANG availability pass failed: {exc}")

            # Deliver to GUI thread → per-event selection dialogs
            if _sigs:
                try:
                    _sigs.psd_done.emit({"_bulletin_avail_results": avail})
                except Exception:
                    pass

        threading.Thread(target=_avail_worker, daemon=True).start()

    def _on_avail_results(payload):
        """Phase 2 (GUI): per-event channel selection, then download."""
        if "_bulletin_avail_results" not in payload:
            return
        _busy(False)   # worker done — user picks channels now
        from PySide6.QtWidgets import QMessageBox

        avail = payload["_bulletin_avail_results"]
        fetch_btn.setEnabled(True)
        import_btn.setEnabled(True)

        # [(orid, orig, [(net,sta,loc,chan)], pre_min, post_min)]
        selections = []
        _restricted = _restrict_stas[0] is not None
        _flt_active = (net_edit.text().strip() not in ('', '*')
                       or sta_edit.text().strip() not in ('', '*'))
        # "Apply to all remaining" state: (chan_key_set, pre_min, post_min)
        # once the user checks the box in a cart.
        _aa = None
        # Batch DB-change notifications across the whole cart loop: each
        # arrivals_changed emit triggers a full arrival+origin table
        # re-read, which dominated multi-hundred-event imports.
        _pruned_orids = []
        _db_dirty = [False]
        _no_meta_orids = []   # events kept w/o data: no channel metadata
        _aa_no_match = []     # events kept w/o data: apply-to-all matched 0

        # Cross-event availability fallback: the worker stamps avail_pct
        # from MUSTANG (actual waveform coverage).  When that pass failed
        # (service down / too many days), fall back to metadata-epoch
        # coverage: rows were epoch-checked per event in phase 1, so
        # (# events a channel appears in) / (# events) approximates it.
        _n_ev = len(avail)
        if _n_ev > 1 and not any(
                'avail_pct' in _r for _o, _og, _rws in avail for _r in _rws):
            _ev_cnt = {}
            for _oid, _og, _rws in avail:
                for _r in _rws:
                    _k = (_r['net'], _r['sta'], _r['loc'], _r['chan'])
                    _ev_cnt[_k] = _ev_cnt.get(_k, 0) + 1
            for _oid, _og, _rws in avail:
                for _r in _rws:
                    _k = (_r['net'], _r['sta'], _r['loc'], _r['chan'])
                    _r['avail_pct'] = 100.0 * _ev_cnt[_k] / _n_ev

        def _flush_changes():
            if _pruned_orids:
                _fetch_sites_for_kept(list(_pruned_orids))
                _pruned_orids.clear()
            if _db_dirty[0]:
                _db_dirty[0] = False
                _s = _sigs_ref()
                if _s:
                    _s.arrivals_changed.emit()

        for ev_i, (orid, orig, rows) in enumerate(avail):
            if not rows:
                if _restricted:
                    # Loaded-only mode: arrivals already pruned — keep the
                    # bulletin even when no extra coverage is available.
                    stat_lbl.setText(
                        f"ORID:{orid}: no additional channel metadata for "
                        f"the loaded stations — bulletin kept, no download.")
                    continue
                if _flt_active:
                    # Net/Sta filter: the filtered station has no metadata
                    # for this event.  Event kept either way — an empty
                    # match must never delete origins.  No modal per event.
                    print(f"  bulletin DL: ORID:{orid} — no channels "
                          f"for the Net/Sta filter, event kept")
                    stat_lbl.setText(
                        f"ORID:{orid}: no channels for the Net/Sta "
                        f"filter — event kept, no download.")
                    continue
                # No modal per event — collect and report once after the
                # cart loop (a Texas-swarm import popped 20+ of these).
                # The EVENT IS KEPT: a failed/empty metadata lookup must
                # never delete origins the analyst imported.
                _no_meta_orids.append(orid)
                print(f"  bulletin DL: ORID:{orid} — no channel metadata "
                      f"for any pick station, event kept, no download")
                continue
            if _aa is not None:
                # Apply-to-all: reuse the earlier cart selection wherever
                # those channels are available for this event.
                _keys, pre_min, post_min = _aa
                chans = []
                _hit3 = set()   # (net, sta, chan) satisfied exactly
                for r in rows:
                    if (r['net'], r['sta'], r['loc'],
                            r['chan']) in _keys:
                        chans.append((r['net'], r['sta'], r['loc'],
                                      r['chan'], r.get('dist_km', 0.0)))
                        _hit3.add((r['net'], r['sta'], r['chan']))
                # Location-code fallback: the same channel can live under
                # a different loc code in another epoch (e.g. NM.PARM HHZ
                # is blank-loc through 2008, '00' from 2009).  Exact-key
                # matching would drop every event on the far side of the
                # instrument swap, so match loc-agnostically for any
                # selected channel not satisfied above (first loc wins —
                # rows are sorted, one row per net/sta/chan).
                _k3 = {(n, s, c) for n, s, _l, c in _keys}
                _n_fb = 0
                for r in rows:
                    k3 = (r['net'], r['sta'], r['chan'])
                    if k3 in _k3 and k3 not in _hit3:
                        chans.append((r['net'], r['sta'], r['loc'],
                                      r['chan'], r.get('dist_km', 0.0)))
                        _hit3.add(k3)
                        _n_fb += 1
                print(f"  bulletin DL: ORID:{orid} — apply-to-all matched "
                      f"{len(chans)} channel(s)"
                      + (f" ({_n_fb} via loc-code fallback)"
                         if _n_fb else ""))
                if not chans:
                    # Event kept either way — no-match must never delete
                    # origins; reported once after the loop.
                    _aa_no_match.append(orid)
                    stat_lbl.setText(
                        f"ORID:{orid}: none of the apply-to-all "
                        f"channels available — event kept, no download.")
                    continue
            else:
                _rem = len(avail) - ev_i - 1
                sel = _availability_dialog(
                    dlg, orid, orig, rows,
                    pre_spin.value(), post_spin.value(),
                    download=_dl_mode[0], remaining=_rem)
                if sel is CANCEL_ALL:
                    _n_left = len(avail) - ev_i
                    if not _restricted:
                        # Same semantics as per-event cancel, applied to
                        # this and every remaining event.
                        for _oid, _og, _rw in avail[ev_i:]:
                            _drop_orphan(_oid, notify=False)
                        _db_dirty[0] = True
                    print(f"  bulletin DL: cancelled all — {_n_left} "
                          f"event(s) skipped")
                    stat_lbl.setText(
                        f"Cancelled — {_n_left} remaining event(s) skipped.")
                    if not _dl_mode[0] or not selections:
                        # Nothing queued for download — done (buttons were
                        # re-enabled before the cart loop).
                        _flush_changes()
                        fetch_btn.setEnabled(True)
                        import_btn.setEnabled(True)
                        return
                    break   # download the events confirmed before the cancel
                if sel is None:
                    if _restricted:
                        continue   # keep the pruned bulletin, skip download
                    _drop_orphan(orid, notify=False)
                    _db_dirty[0] = True
                    continue
                if _rem > 0:
                    chans, pre_min, post_min, _apply_all = sel
                else:
                    chans, pre_min, post_min = sel
                    _apply_all = False
                if not chans:
                    if _restricted:
                        continue   # keep the pruned bulletin, skip download
                    _drop_orphan(orid, notify=False)
                    _db_dirty[0] = True
                    continue
                if _apply_all:
                    _keys = {(c[0], c[1], c[2], c[3]) for c in chans}
                    # Preview the batch before committing: match the
                    # selection against every remaining event's rows
                    # (loc-agnostic, same as the loop) so a mistake
                    # costs nothing.
                    _k3 = {(n, s, c) for n, s, _l, c in _keys}
                    _rem_evs = avail[ev_i + 1:]
                    _per = [len({(r['net'], r['sta'], r['chan'])
                                 for r in _rws2
                                 if (r['net'], r['sta'],
                                     r['chan']) in _k3})
                            for _oid2, _og2, _rws2 in _rem_evs]
                    _tot = sum(_per)
                    _n0 = sum(1 for _x in _per if _x == 0)
                    _pv = QMessageBox(dlg)
                    _pv.setIcon(QMessageBox.Icon.Question)
                    _pv.setWindowTitle("Apply to All — Preview")
                    _pv.setStyleSheet(
                        f"background:{theme.get('BG_PANEL')}; "
                        f"color:{theme.get('FG_TEXT')};")
                    _pv.setText(
                        f"{len(_rem_evs)} remaining event(s)  ·  "
                        f"{len(_keys)} selected channel(s)\n\n"
                        f"≈ {_tot} channel download(s) expected "
                        f"(avg {_tot / max(len(_rem_evs), 1):.1f} per "
                        f"event).\n"
                        f"{_n0} event(s) match none of the selected "
                        f"channels — they will be KEPT without "
                        f"waveforms.\n\nProceed?")
                    _go = _pv.addButton(
                        "Proceed", QMessageBox.ButtonRole.AcceptRole)
                    _pv.addButton("Choose per event",
                                  QMessageBox.ButtonRole.RejectRole)
                    _pv.exec()
                    if _pv.clickedButton() is _go:
                        _aa = (_keys, pre_min, post_min)
                    # else: _aa stays None — per-event carts continue
            if not _restricted:
                # Keep only bulletin arrivals for the stations chosen in
                # the cart — loaded-only mode already pruned to the
                # loaded stations (cart only governs the download there).
                _prune_unselected_arrivals(
                    orid, {str(c[1]).strip() for c in chans},
                    notify=False)
                _db_dirty[0] = True
                _pruned_orids.append(orid)
            if not _dl_mode[0]:
                continue   # Bulletin Only — cart gates arrivals, no download
            # Skip channels whose event window is already covered by a
            # loaded trace (e.g. a previous bulletin run on this event)
            # so GWV doesn't re-download and replicate data.
            if chans:
                _ot = float(orig.get('time', 0))
                _t0 = _ot - pre_min * 60.0
                _t1 = _ot + post_min * 60.0
                _kept = [c for c in chans
                         if not _loaded_dup(c[0], c[1], c[3], _t0, _t1,
                                            loc=c[2])]
                _n_skip = len(chans) - len(_kept)
                if _n_skip:
                    print(f"  bulletin DL: ORID:{orid} — {_n_skip} "
                          f"channel(s) already loaded, not re-downloading")
                if not _kept:
                    stat_lbl.setText(
                        f"ORID:{orid}: all selected channels already "
                        f"loaded — bulletin imported, no download needed.")
                    continue   # keep the imported origin/arrivals
                chans = _kept
            selections.append((orid, orig, chans, pre_min, post_min))

        _flush_changes()

        if _no_meta_orids or _aa_no_match:
            _parts = []
            def _idlist(_os):
                _s = ", ".join(str(o) for o in _os[:12])
                if len(_os) > 12:
                    _s += f", … ({len(_os) - 12} more)"
                return _s
            if _no_meta_orids:
                _parts.append(
                    f"{len(_no_meta_orids)} event(s) had no channel "
                    f"metadata for any pick station.\n"
                    f"ORIDs: {_idlist(_no_meta_orids)}")
            if _aa_no_match:
                _parts.append(
                    f"{len(_aa_no_match)} event(s) matched none of the "
                    f"apply-to-all channels.\n"
                    f"ORIDs: {_idlist(_aa_no_match)}")
            msg = QMessageBox(dlg)
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle("No Channels Available")
            msg.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            msg.setText("\n\n".join(_parts)
                        + "\n\nThese events were KEPT (bulletin imported, "
                          "no waveforms downloaded).")
            msg.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
            msg.exec()

        if not _dl_mode[0]:
            stat_lbl.setText(
                "Bulletin import complete — kept arrivals for the "
                "selected stations only.")
            return   # buttons already re-enabled above; no download

        if not selections:
            stat_lbl.setText("No channels selected.")
            fetch_btn.setEnabled(True)
            import_btn.setEnabled(True)
            return

        stat_lbl.setText(
            f"Downloading waveforms for {len(selections)} event(s)…")
        fetch_btn.setEnabled(False)
        import_btn.setEnabled(False)
        _busy(True)

        def _wf_worker():
            """Phase 3: download exactly the selected channels.

            All events' request windows are coalesced into shared
            get_waveforms_bulk POSTs (the FDSN bulk endpoint takes any
            number of time windows), then demultiplexed back per event.
            One HTTP round trip per _CHUNK windows instead of one per
            event — a 415-event single-channel import goes from ~415
            requests to ~9."""
            from obspy import UTCDateTime as _UTC, Stream as _Stream
            from ..datasources.fdsn_client import make_fdsn_client as _Client
            _sigs = _sigs_ref()

            # Extend end times per channel so the slowest predicted
            # arrivals stay in view at any range (+ 5 min margin each):
            #  • infrasound — latest Kulichkov celerity window
            #    (thermospheric It, down to 0.180 km/s)
            #  • seismic — dispersed surface-wave tail at 2.5 km/s,
            #    which is always later than core/mantle body phases
            #    (PKP tops out ~20 min) at the distances where they
            #    appear, so it bounds everything seismic.
            from ..predictions import _KULICHKOV_WINDOWS
            _c_slow = min(w[1] for w in _KULICHKOV_WINDOWS)  # km/s
            _SEIS_GV_SLOW = 2.5   # km/s — slowest seismic group velocity

            # Per-event request windows + one global bulk list
            ev_reqs = []   # (orid, orig, chans, wins, t0)
            all_bulk = []
            for orid, orig, chans, pre_min, post_min in selections:
                o_time = float(orig.get('time', 0))
                t0 = _UTC(o_time) - int(pre_min * 60)
                t1 = _UTC(o_time) + int(post_min * 60)

                def _chan_t1(chan, dist_km):
                    if dist_km <= 0 or len(chan) < 2:
                        return t1
                    if chan[1].upper() == 'D':
                        return max(t1, _UTC(o_time) + dist_km / _c_slow + 300)
                    return max(t1, _UTC(o_time)
                               + dist_km / _SEIS_GV_SLOW + 300)

                # Cart locations come from the inventory, so a blank one IS
                # the blank-loc channel: request it as FDSN '--'.  As '*' it
                # matched every location (TA.POKR '' pulled in .01 too →
                # duplicate .01 lanes).
                wins = [(net or '*', sta, loc if loc else '--', chan, t0,
                         _chan_t1(chan, dist_km))
                        for net, sta, loc, chan, dist_km in chans]
                ev_reqs.append((orid, orig, chans, wins, t0))
                all_bulk.extend(wins)

            # Download in chunks — one giant bulk request for hundreds
            # of windows (long infrasound spans especially) times out
            # and loses everything; chunking keeps each response small
            # and lets partial failures cost only that chunk.
            _CHUNK = 50
            st_all = _Stream()
            inv = None
            server_down = [None]      # reason string once the server gave up
            quota_hit = [False]       # HTTP 429: download limit reached
            chunks_ok = [0]
            n_chunks = 0
            try:
                client = _Client("EARTHSCOPE", timeout=120)
                n_chunks = (len(all_bulk) + _CHUNK - 1) // _CHUNK
                for ci in range(n_chunks):
                    if server_down[0]:
                        break        # server is down — don't hammer it
                    part = all_bulk[ci * _CHUNK:(ci + 1) * _CHUNK]
                    for attempt in range(len(_RETRY_WAITS) + 1):
                        if _sigs:
                            try:
                                _sigs.status.emit(
                                    f"Bulletin DL: chunk {ci+1}/{n_chunks} "
                                    f"({len(part)} window(s), "
                                    f"{len(selections)} event(s))"
                                    + (f" — attempt {attempt + 1}"
                                       if attempt else "") + "…")
                            except Exception:
                                pass
                        try:
                            st_all += client.get_waveforms_bulk(part) \
                                or _Stream()
                            chunks_ok[0] += 1
                            break
                        except Exception as exc:
                            print(f"  bulletin DL chunk {ci+1}/{n_chunks}: "
                                  f"{exc}")
                            from ..datasources.fdsn_client import is_download_limit
                            if is_download_limit(exc):
                                # quota: blocked until the hour / midnight
                                # UTC — retrying only wastes time
                                server_down[0] = "429 download limit reached"
                                quota_hit[0] = True
                                break
                            why = _server_unavailable(exc)
                            if why is None:
                                break            # a real error — next chunk
                            if attempt == len(_RETRY_WAITS):
                                server_down[0] = why
                                break
                            wait = _RETRY_WAITS[attempt]
                            print(f"  bulletin DL: {why} — retrying chunk "
                                  f"{ci+1} in {wait:g} s")
                            if _sigs:
                                try:
                                    _sigs.status.emit(
                                        f"Bulletin DL: EarthScope busy ({why}) "
                                        f"— retrying chunk {ci+1}/{n_chunks} "
                                        f"in {wait:g} s…")
                                except Exception:
                                    pass
                            _time.sleep(wait)
                # ONE coordinate metadata query across all events —
                # was one get_stations round trip per event.
                if st_all:
                    try:
                        _stas = sorted({w[1] for w in all_bulk})
                        _g0 = min(w[4] for w in all_bulk)
                        _g1 = max(w[5] for w in all_bulk)
                        for si in range(0, len(_stas), 200):
                            _part = _stas[si:si + 200]
                            _iv = client.get_stations(
                                network='*', station=','.join(_part),
                                starttime=_g0, endtime=_g1,
                                level='channel')
                            inv = _iv if inv is None else inv + _iv
                    except Exception as exc:
                        print(f"  bulletin DL coords: {exc}")
            except Exception as exc:
                print(f"  bulletin DL: {exc}")

            # Overlapping windows for the same channel (dense event
            # sequences) can make the server return duplicate segments —
            # drop exact duplicates before demultiplexing.
            _seen_tr = set()
            _uniq = _Stream()
            for tr in st_all:
                key = (tr.id, float(tr.stats.starttime),
                       float(tr.stats.endtime))
                if key in _seen_tr:
                    continue
                _seen_tr.add(key)
                _uniq += tr
            st_all = _uniq

            # Dense sequences (swarms) make request windows overlap, and
            # the server answers with one segment PER requested window —
            # dozens of overlapping, non-identical segments per channel
            # that the exact-duplicate check above cannot catch.  Merge
            # each channel's segments into contiguous spans (real data
            # gaps stay split) so the demux below slices exactly one cut
            # per event window instead of one per overlapping segment.
            # IMPORTANT: never Stream.merge() a whole channel at once —
            # merge allocates ONE array spanning earliest→latest segment,
            # so a catalog whose events span years explodes to hundreds
            # of GB.  Instead, group segments that actually overlap (or
            # abut) in time and merge only within each group, so the
            # allocated span is bounded by the group's extent.
            _by_id = {}
            for tr in st_all:
                _by_id.setdefault(tr.id, _Stream()).append(tr)
            _merged = _Stream()

            def _flush_group(_tid, group):
                if len(group) == 1:
                    _merged.append(group[0])
                    return
                g = _Stream(group)
                try:
                    g.merge(method=1, fill_value=None)
                    _merged.extend(g.split())
                except Exception as exc:
                    print(f"  bulletin DL merge {_tid}: {exc} — "
                          f"keeping {len(group)} raw segment(s)")
                    _merged.extend(group)

            for _tid, _st_id in _by_id.items():
                trs = sorted(_st_id,
                             key=lambda tr: float(tr.stats.starttime))
                group = [trs[0]]
                gend = float(trs[0].stats.endtime)
                for tr in trs[1:]:
                    if float(tr.stats.starttime) <= gend + 1.0:
                        group.append(tr)
                        gend = max(gend, float(tr.stats.endtime))
                    else:
                        _flush_group(_tid, group)
                        group = [tr]
                        gend = float(tr.stats.endtime)
                _flush_group(_tid, group)
            del _by_id
            st_all = _merged

            # Demultiplex: hand each event the cuts matching its own
            # request windows (station/channel match, net/loc unless
            # wildcarded, sliced to the requested window).
            results = []   # [(orid, orig, requested_chans, Stream)]
            for orid, orig, chans, wins, t0 in ev_reqs:
                st = _Stream()
                _cut_keys = set()   # one cut per trace per event
                for net, sta, loc, chan, w0, w1 in wins:
                    _want = '' if loc == '--' else loc
                    for tr in st_all:
                        s_ = tr.stats
                        if s_.station != sta or s_.channel != chan:
                            continue
                        if net != '*' and s_.network != net:
                            continue
                        if loc != '*' and (s_.location or '') != _want:
                            continue
                        if s_.endtime <= w0 or s_.starttime >= w1:
                            continue
                        try:
                            cut = tr.slice(w0, w1)
                        except Exception:
                            continue
                        if cut is not None and cut.stats.npts:
                            _ck = (cut.id, round(float(cut.stats.starttime), 2))
                            if _ck in _cut_keys:
                                continue
                            _cut_keys.add(_ck)
                            st += cut
                if inv is not None:
                    for tr in st:
                        try:
                            coords = inv.get_coordinates(tr.id, t0)
                            if not hasattr(tr.stats, 'sac'):
                                tr.stats.sac = {}
                            tr.stats.sac['stla'] = coords['latitude']
                            tr.stats.sac['stlo'] = coords['longitude']
                            tr.stats.sac['stel'] = coords.get(
                                'elevation', 0.0)
                        except Exception:
                            pass
                        # channel orientation: without it the SAC loader
                        # has no hang, and 3C tools cannot rotate
                        try:
                            o_ = inv.get_orientation(tr.id, t0)
                            if o_.get('azimuth') is not None:
                                tr.stats.sac['cmpaz'] = float(o_['azimuth'])
                            if o_.get('dip') is not None:
                                # SEED dip −90 = up; SAC cmpinc 0 = up
                                tr.stats.sac['cmpinc'] = float(o_['dip']) + 90.0
                        except Exception:
                            pass
                results.append((orid, orig, chans, st))

            if _sigs:
                try:
                    _sigs.psd_done.emit({
                        "_bulletin_dl_results": results,
                        "_bulletin_dl_server": {
                            "down": server_down[0], "chunks_ok": chunks_ok[0],
                            "n_chunks": n_chunks, "quota": quota_hit[0]}})
                except Exception:
                    pass

        threading.Thread(target=_wf_worker, daemon=True).start()

    def _on_dl_results(payload):
        """Process download results on the GUI thread — per-event popups."""
        if "_bulletin_dl_results" not in payload:
            return

        from PySide6.QtWidgets import QMessageBox
        from obspy import Stream as _Stream, UTCDateTime as _UTC2

        results = payload["_bulletin_dl_results"]
        _srv = payload.get("_bulletin_dl_server") or {}
        _server_down = _srv.get("down")
        fetch_btn.setEnabled(True)
        import_btn.setEnabled(True)
        _busy(False)

        if not results:
            stat_lbl.setText("No results.")
            return

        all_streams = _Stream()
        n_accepted = 0
        _yes_all = False       # "Yes to All" — accept remaining w/o asking
        _no_data = []          # events with no waveforms (origins removed)

        for res_i, (orid, orig, req_chans, st) in enumerate(results):
            o_time = float(orig.get('time', 0))
            lat = float(orig.get('lat', 0))
            lon = float(orig.get('lon', 0))
            mb = orig.get('mb', -999.0)
            mag_s = f"M{mb:.1f}" if mb and mb != -999.0 else ""

            t_str = ""
            try:
                t_str = str(_UTC2(o_time))[:19]
            except Exception:
                pass

            # Safety net: drop any downloaded trace whose span is already
            # covered by a loaded trace (loc-wildcard requests can slip
            # past the pre-download filter).
            _got = set((tr.stats.station, tr.stats.channel) for tr in st)
            _n_before = len(st)
            st = _Stream([tr for tr in st if not _loaded_dup(
                tr.stats.network, tr.stats.station, tr.stats.channel,
                float(tr.stats.starttime), float(tr.stats.endtime),
                loc=tr.stats.location)])
            n_dup = _n_before - len(st)
            if n_dup:
                print(f"  bulletin DL: ORID:{orid} — {n_dup} downloaded "
                      f"trace(s) already loaded, dropped")

            # Provenance: these cuts were fetched FOR this origin — carried
            # to a wftag row (tagname='orid') once wfdisc rows get wfids.
            for tr in st:
                tr._orid = int(orid)

            n_traces = len(st)
            n_requested = len(set(c[1] for c in req_chans))
            missing = [f"{sta}.{chan}" for _n, sta, _l, chan, _d in req_chans
                       if (sta, chan) not in _got]
            miss_s = ""
            if missing:
                _shown = ", ".join(missing[:12])
                if len(missing) > 12:
                    _shown += f", … ({len(missing) - 12} more)"
                miss_s = f"\n\nNo data returned for: {_shown}"

            if n_traces == 0 and n_dup > 0:
                # Everything requested is already loaded — keep the
                # imported bulletin metadata, nothing to add.
                n_accepted += 1
                continue

            if n_traces == 0:
                # No data — the EVENT IS KEPT (bulletin imported, no
                # waveforms).  An empty download must never delete
                # origins the analyst imported.  Reported in ONE summary
                # popup after the loop (a wrong network/station used to
                # mean one modal per event).
                _no_data.append(f"ORID:{orid}  {t_str}  {mag_s}".rstrip())
                continue

            # Data available — accept silently under "Yes to All"
            if _yes_all:
                all_streams += st
                n_accepted += 1
                continue

            # ... otherwise ask user
            n_stas = len(set(tr.stats.station for tr in st))
            msg = QMessageBox(dlg)
            msg.setIcon(QMessageBox.Icon.Question)
            msg.setWindowTitle("Import Event?")
            msg.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            msg.setText(
                f"ORID:{orid}  {lat:.1f}°  {lon:.1f}°  {mag_s}\n"
                f"{t_str}\n\n"
                f"Downloaded {n_traces} trace(s) from "
                f"{n_stas}/{n_requested} stations."
                + (f"\n{n_dup} trace(s) already loaded — dropped."
                   if n_dup else "")
                + f"{miss_s}\n\n"
                f"Import this event and its waveforms?")
            yes_btn = msg.addButton("Yes", QMessageBox.ButtonRole.AcceptRole)
            yes_all_btn = None
            if res_i < len(results) - 1:
                yes_all_btn = msg.addButton(
                    "Yes to All", QMessageBox.ButtonRole.AcceptRole)
            skip_btn = msg.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
            cancel_btn = msg.addButton("Cancel All", QMessageBox.ButtonRole.DestructiveRole)
            msg.exec()

            clicked = msg.clickedButton()
            if clicked == cancel_btn:
                # Remove the orphan origins of this event AND every
                # remaining unprocessed one, then stop — leaving them
                # would strand origins with no waveforms.
                db = _st._db[0]
                if db is not None:
                    try:
                        from ..dialogs.metadata_dialog import _cascade_delete_by_orid
                        for _co, _o2, _c2, _s2 in results[res_i:]:
                            _cascade_delete_by_orid(_co, notify=False)
                        _s3 = _sigs_ref()
                        if _s3:
                            _s3.arrivals_changed.emit()
                    except Exception:
                        pass
                break
            if clicked == yes_all_btn and yes_all_btn is not None:
                _yes_all = True
                all_streams += st
                n_accepted += 1
                continue
            elif clicked == skip_btn or clicked != yes_btn:
                # Remove orphan origin
                db = _st._db[0]
                if db is not None:
                    try:
                        from ..dialogs.metadata_dialog import _cascade_delete_by_orid
                        _cascade_delete_by_orid(orid)
                    except Exception:
                        pass
                continue

            # Accepted — keep metadata, accumulate traces
            all_streams += st
            n_accepted += 1

        if _server_down and _srv.get("quota"):
            # HTTP 429 — the download limit, not an outage
            from ..datasources.fdsn_client import DOWNLOAD_LIMIT_MSG
            _ok, _n = _srv.get("chunks_ok", 0), _srv.get("n_chunks", 0)
            msg = QMessageBox(dlg)
            msg.setIcon(QMessageBox.Icon.Warning)
            msg.setWindowTitle("Download Limit Reached")
            msg.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            msg.setText(
                f"{DOWNLOAD_LIMIT_MSG}\n\n"
                f"{_ok} of {_n} download chunk(s) completed before the "
                f"limit.  The bulletin was imported: origins, arrivals and "
                f"magnitudes are kept.  Fetch the missing waveforms later "
                f"with Analyze ▸ Location ▸ Fetch More Data for Event….")
            msg.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
            msg.exec()
        elif _server_down:
            # The data center refused the requests (busy / maintenance) —
            # say so plainly; the bulletin is KEPT either way.
            _ok, _n = _srv.get("chunks_ok", 0), _srv.get("n_chunks", 0)
            msg = QMessageBox(dlg)
            msg.setIcon(QMessageBox.Icon.Warning)
            msg.setWindowTitle("Waveform Server Unavailable")
            msg.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            msg.setText(
                f"EarthScope's waveform service is unavailable right now "
                f"({_server_down}).  GWV retried and stopped after "
                f"{_ok} of {_n} download chunk(s) succeeded.\n\n"
                "The bulletin was imported: origins, arrivals and "
                "magnitudes are kept"
                + (f"; {len(_no_data)} event(s) have no waveforms yet"
                   if _no_data else "") + ".\n\n"
                "Try the waveform download again later, when the server "
                "is back up — Analyze ▸ Location ▸ Fetch More Data for "
                "Event… fetches the picked stations of the active origin.")
            msg.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
            msg.exec()
        elif _no_data:
            _shown = "\n".join(_no_data[:15])
            if len(_no_data) > 15:
                _shown += f"\n… ({len(_no_data) - 15} more)"
            msg = QMessageBox(dlg)
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle("No Data Available")
            msg.setStyleSheet(
                f"background:{theme.get('BG_PANEL')}; "
                f"color:{theme.get('FG_TEXT')};")
            msg.setText(
                f"No waveform data returned for {len(_no_data)} event(s) — "
                f"events KEPT (bulletin imported, no waveforms):\n\n{_shown}")
            msg.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
            msg.exec()

        # Load accepted traces via the normal _finish_load pipeline.
        # Write each trace as SAC to a temp dir so they have file paths
        # (needed for project save/reload — traces without paths produce
        # broken wfdisc rows with dir='-').
        if len(all_streams) > 0:
            import os
            from ..dsp import build_unique_traces

            _cache_dir = os.path.join(
                os.path.expanduser("~"), ".cache", "gwv", "bulletin")
            os.makedirs(_cache_dir, exist_ok=True)

            for tr in all_streams:
                # Write to SAC cache file
                # Location code is part of the identity: without it
                # IU.COLA.00.BHZ and IU.COLA.10.BHZ shared one file and
                # the second download overwrote the first.
                _fname = (f"{tr.stats.network}.{tr.stats.station}."
                          f"{tr.stats.location}.{tr.stats.channel}."
                          f"{tr.stats.starttime.strftime('%Y%m%dT%H%M%S')}.sac")
                _fpath = os.path.join(_cache_dir, _fname)
                try:
                    tr.write(_fpath, format='SAC')
                    tr._file_path = _fpath
                except Exception:
                    tr._file_path = None

            # Import station metadata from SAC headers into DB before
            # emitting loaded — otherwise _check_metadata_on_load fires
            # before metadata exists and shows a spurious warning.
            from ..trace_io import _extract_sac_metadata
            sac_meta = _extract_sac_metadata(all_streams)
            db = _st._db[0]
            try:
                if sac_meta['site']:
                    db.import_site(sac_meta['site'], insert_only=True)
                if sac_meta['sitechan']:
                    db.import_sitechan(sac_meta['sitechan'],
                                       insert_only=True)
            except Exception as _e:
                print(f"  bulletin SAC metadata import: {_e}")

            existing = _st.state.get('unique_traces', [])
            _st.state['load_mode'] = 'append' if existing else 'fresh'
            _st.state['_n_loading_files'] = len(all_streams)

            # Let _finish_load handle the merge and rendering
            unique = build_unique_traces(all_streams)
            s = _sigs_ref()
            if s:
                s.loaded.emit(unique)

        # Refresh event bar
        bar = _st._event_bar[0]
        if bar:
            bar.refresh()

        # Events the analyst Skipped / Cancelled were removed in the loop;
        # events with NO waveforms are kept (bulletin imported) — never
        # delete them here (this used to wipe the whole bulletin whenever
        # no traces arrived, e.g. during a server outage).
        if n_accepted > 0:
            stat_lbl.setText(
                f"Imported {n_accepted} event(s), "
                f"{len(all_streams)} traces loaded."
                + (f"  {len(_no_data)} event(s) without waveforms."
                   if _no_data else ""))
        elif _no_data:
            stat_lbl.setText(
                f"Bulletin imported for {len(_no_data)} event(s) — no "
                f"waveforms"
                + (" (download limit reached; try again after the reset)."
                   if _srv.get("quota") else
                   " (server unavailable; try again later)."
                   if _server_down else "."))
        else:
            stat_lbl.setText("No events imported.")

    # Connect availability + download results handlers
    s2 = _sigs_ref()
    if s2:
        from ..signals import connect_until_closed
        connect_until_closed(dlg, s2.psd_done, _on_avail_results)
        connect_until_closed(dlg, s2.psd_done, _on_dl_results)

        # Mirror the workers' per-event progress (which normally goes to
        # the main-window status bar) into this dialog's status label so
        # it's obvious the availability query / download is still working.
        def _mirror_status(msg):
            if str(msg).startswith("Bulletin "):
                stat_lbl.setText(msg)
        connect_until_closed(dlg, s2.status, _mirror_status)

    import_btn.clicked.connect(lambda: _import(fetch_waveforms=False))
    fetch_btn.clicked.connect(lambda: _import(fetch_waveforms=True))

    dlg.show()
