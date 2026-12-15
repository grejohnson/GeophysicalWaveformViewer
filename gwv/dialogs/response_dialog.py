# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/response_dialog.py — Instrument response viewer and deconvolution toggle.

Non-blocking dialog to plot instrument response and toggle deconvolution.
Shows amplitude (dB) and phase (°) vs frequency on log-x axes using
PyQtGraph.  Uses the ObsPy Inventory stored after an FDSN download, or an
inventory loaded from a response file (StationXML, dataless SEED, RESP,
XSEED, or IRIS-dialect SACPZ).
"""
from gwv.constants import dbg as _dbg
import os
import re
import threading

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog,
    QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import QTimer
import pyqtgraph as pg
from ..datasources.fdsn_client import make_fdsn_client

from .. import state as _st
from .. import theme
from ..dsp import _compute_response
from ..signals import _sigs_ref


class _LogAxisItem(pg.AxisItem):
    """Y-axis that formats tick labels as '1eN' instead of PyQtGraph's '10^N'."""
    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            try:
                exp = int(round(v))
                out.append(f"1e{exp}")
            except Exception:
                out.append("")
        return out


def _synthesize_missing_responses(inv, traces):
    """Beam/refsta response synthesis — clone-from-element + mean sensitivity.

    Loaded stations absent from a fetched inventory are usually FK-beam
    refstas (e.g. I53US): reference points, not instrumented stations, so
    no data center can serve them.  A delay-and-sum beam divided by N stays
    in element counts, so the element response IS the beam response — except
    the beam's effective sensitivity is the MEAN of the element
    sensitivities.  For each loaded (network, channel) group, any loaded
    station missing from `inv` gets a deep copy of the first fetched
    element's station entry, renamed, with each epoch's sensitivity (and a
    stage gain, so ObsPy's evalresp stage chain follows) scaled to the mean
    over the group's elements covering that epoch.

    Mutates `inv` in place.  Returns a list of note strings for the status
    bar (e.g. "I53US ← I53H1 (mean of 8 elements)").
    """
    import copy
    from collections import defaultdict
    notes = []
    if inv is None:
        return notes

    want = defaultdict(set)          # (net, chan) → loaded station codes
    for tr in traces:
        want[(tr.stats.network, tr.stats.channel)].add(tr.stats.station)

    def _sens(c):
        try:
            v = float(c.response.instrument_sensitivity.value)
            return v if v > 0 else None
        except Exception:
            return None

    def _covers(c, t):
        return (c.start_date is not None and c.start_date <= t
                and (c.end_date is None or c.end_date > t))

    for (net, chan), stas in sorted(want.items()):
        got = set()
        for n in inv:
            if n.code != net:
                continue
            for s in n:
                if any(c.code == chan for c in s.channels):
                    got.add(s.code)
        missing = sorted(stas - got)
        donors  = sorted(stas & got)
        if not missing or not donors:
            continue
        donor = donors[0]
        sel = inv.select(network=net, station=donor, channel=chan)
        if not sel.networks:
            continue
        for sta in missing:
            new_net = copy.deepcopy(sel.networks[0])
            for s in new_net.stations:
                s.code = sta
            n_elems = 0
            for s in new_net.stations:
                for c in s.channels:
                    d_sens = _sens(c)
                    if d_sens is None or c.start_date is None:
                        continue
                    # Mean element sensitivity over this epoch — every
                    # fetched element whose epoch covers the clone's start.
                    vals = []
                    for n2 in inv:
                        if n2.code != net:
                            continue
                        for s2 in n2:
                            if s2.code not in donors:
                                continue
                            for c2 in s2.channels:
                                if c2.code == chan and _covers(c2, c.start_date):
                                    v = _sens(c2)
                                    if v is not None:
                                        vals.append(v)
                                    break
                    if not vals:
                        continue
                    n_elems = max(n_elems, len(vals))
                    f = (sum(vals) / len(vals)) / d_sens
                    if abs(f - 1.0) < 1e-9:
                        continue
                    c.response.instrument_sensitivity.value = d_sens * f
                    for stg in c.response.response_stages:
                        if getattr(stg, "stage_gain", None):
                            stg.stage_gain = float(stg.stage_gain) * f
                            break
            inv.networks.append(new_net)
            notes.append(f"{sta} ← {donor}"
                         + (f" (mean of {n_elems} elements)" if n_elems > 1
                            else ""))
    return notes


def response_dialog():
    """
    Non-blocking dialog to plot instrument response and toggle deconvolution.

    Shows amplitude (dB) and phase (°) vs frequency on log-x axes using
    PyQtGraph.  Uses the ObsPy Inventory stored after an FDSN download, or an
    inventory loaded from a response file (StationXML, dataless SEED, RESP,
    XSEED, or IRIS-dialect SACPZ).
    """
    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Instrument Response")
    dlg.resize(820, 580)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_DIM')};")

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    mono = QFont("Arial", 12)

    def _lbl2(text):
        l = QLabel(text)
        l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    def _combo(items):
        c = QComboBox()
        c.addItems(items)
        c.setFont(mono)
        c.setStyleSheet(
            f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:3px 6px; }}"
            f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"selection-background-color:{theme.get('ACCENT')}; }}"
        )
        return c

    # ── Top control row ───────────────────────────────────────────────────────
    top_w = QWidget()
    top_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    top_l = QHBoxLayout(top_w)
    top_l.setContentsMargins(0, 0, 0, 0)
    top_l.setSpacing(8)

    top_l.addWidget(_lbl2("Channel:"))

    # Channel entries: ONE row per unique NET.STA.LOC.CHAN — no epoch dates.
    # The tool figures out the epoch itself: the representative trace's
    # starttime drives epoch-aware inventory selection in _compute_response,
    # and the info bar reports whether the loaded responses cover ALL of the
    # loaded data for the selected channel (and which times are missing).
    from types import SimpleNamespace

    def _shim(bid, sr, t0=None):
        net, sta, loc, chan = bid.split(".", 3)
        return SimpleNamespace(id=bid, stats=SimpleNamespace(
            network=net, station=sta, location=loc, channel=chan,
            sampling_rate=sr, starttime=t0))

    def _resp_epochs(bid):
        """Sorted [(start, end)] of inventory epochs carrying a usable
        response (stages or overall sensitivity) for this channel."""
        inv = _st._inventory[0]
        if inv is None:
            return []
        net, sta, loc, chan = bid.split(".", 3)
        eps = []
        try:
            sel = inv.select(network=net, station=sta,
                             location=loc, channel=chan)
            for n in sel:
                for s in n:
                    for c in s:
                        if c.start_date is None:
                            continue
                        r = c.response
                        if r is None or not (
                                r.response_stages
                                or r.instrument_sensitivity is not None):
                            continue
                        eps.append((c.start_date, c.end_date))
        except Exception as e:
            _dbg(2, f"response_dialog._resp_epochs: {e}")
        eps.sort(key=lambda p: p[0])
        return eps

    def _build_entries():
        """[{'label','base','tr','trs'}] — ONE row per unique channel."""
        inv    = _st._inventory[0]
        traces = _st.state["unique_traces"]
        by_base = {}
        for tr in traces:
            by_base.setdefault(tr.id, []).append(tr)
        bases = list(by_base)
        sr_hint = {}
        # No traces loaded → fall back to the loaded inventory so responses
        # can still be inspected.
        if not bases and inv is not None:
            for n in inv:
                for s in n:
                    for c in s:
                        bid = f"{n.code}.{s.code}.{c.location_code or ''}.{c.code}"
                        if bid not in by_base:
                            by_base[bid] = []
                            bases.append(bid)
                            if c.sample_rate:
                                sr_hint[bid] = float(c.sample_rate)
        entries = []
        for bid in bases:
            trs = sorted(by_base[bid], key=lambda t: t.stats.starttime)
            sr  = (float(trs[0].stats.sampling_rate) if trs
                   else sr_hint.get(bid, 100.0))
            epochs = _resp_epochs(bid)
            if not trs:
                e0 = epochs[0][0] if epochs else None
                entries.append({"label": bid, "base": bid, "trs": [],
                                "tr": _shim(bid, sr, e0)})
                continue
            # Representative trace: first loaded trace covered by a response
            # epoch (so the plot shows the epoch that actually applies).
            rep = next((t for t in trs
                        if any(e0 <= t.stats.starttime
                               and (e1 is None or t.stats.starttime < e1)
                               for e0, e1 in epochs)), trs[0])
            entries.append({"label": bid, "base": bid, "trs": trs, "tr": rep})
        return entries

    def _coverage_note(ent):
        """Info-bar coverage verdict for the selected channel: do the loaded
        response epochs cover ALL loaded data?  If not, which times miss."""
        trs = ent.get("trs") or []
        if not trs:
            return ""
        epochs = _resp_epochs(ent["base"])
        if not epochs:
            return "NO response loaded for this channel"
        missing = []
        for t in trs:
            t0, t1 = t.stats.starttime, t.stats.endtime
            if not any(e0 <= t0 and (e1 is None or e1 >= t1)
                       for e0, e1 in epochs):
                missing.append((t0, t1))
        if not missing:
            n = len(epochs)
            return ("response covers all loaded data"
                    + (f" ({n} epochs)" if n > 1 else ""))
        txt = ";  ".join(f"{str(t0)[:19]} – {str(t1)[:19]}"
                         for t0, t1 in missing[:3])
        if len(missing) > 3:
            txt += f"  (+{len(missing) - 3} more)"
        return f"response MISSING for: {txt}"

    _entries = [_build_entries()]
    sta_box = _combo([e["label"] for e in _entries[0]]
                     if _entries[0] else ["(no data loaded)"])
    # Pre-select the current spectrogram station if possible
    if _st._sgram_sta[0]:
        for i, e in enumerate(_entries[0]):
            if _st._sgram_sta[0] in e["base"]:
                sta_box.setCurrentIndex(i); break

    def _current_tr():
        """Representative trace (or shim) for the selected combo entry."""
        idx = sta_box.currentIndex()
        ents = _entries[0]
        return ents[idx]["tr"] if 0 <= idx < len(ents) else None

    def _rebuild_channel_box():
        """Re-derive entries (after fetch/load) preserving the selection."""
        prev = None
        if 0 <= sta_box.currentIndex() < len(_entries[0]):
            prev = _entries[0][sta_box.currentIndex()]
        _entries[0] = _build_entries()
        sta_box.blockSignals(True)
        sta_box.clear()
        sta_box.addItems([e["label"] for e in _entries[0]]
                         or ["(no data loaded)"])
        if prev is not None and _entries[0]:
            idx = next((i for i, e in enumerate(_entries[0])
                        if e["label"] == prev["label"]), None)
            if idx is None:
                idx = next((i for i, e in enumerate(_entries[0])
                            if e["base"] == prev["base"]), 0)
            sta_box.setCurrentIndex(idx)
        sta_box.blockSignals(False)

    sta_box.setToolTip(
        "Unique loaded channels (NET.STA.LOC.CHAN).  The info bar below\n"
        "reports whether the loaded responses cover all of this channel's\n"
        "loaded data, and which time ranges are missing if not.")
    top_l.addWidget(sta_box)

    top_l.addWidget(_lbl2("Output:"))
    # "PRESSURE" maps to DISP internally — for infrasound/pressure sensors
    # evalresp with output=DISP returns counts→Pa when stages describe pressure
    _OUT_KEYS    = ["VEL",          "DISP",             "ACC",                "PRESSURE"]
    _OUT_LABELS  = ["Velocity (m/s)", "Displacement (m)", "Acceleration (m/s²)", "Pressure (Pa)"]
    # For pressure (infrasound) sensors, ObsPy output="VEL" deconvolves H(f)
    # directly (counts → Pa) without the 1/(iω) integration that "DISP" applies.
    # Using "DISP" would give Pa·s instead of Pa, which is physically wrong.
    _OUT_EVALRESP = {"VEL": "VEL", "DISP": "DISP", "ACC": "ACC", "PRESSURE": "VEL"}
    out_box = _combo(_OUT_LABELS)
    cur_out = _st.state.get("resp_output", "VEL")
    if cur_out in _OUT_KEYS:
        out_box.setCurrentIndex(_OUT_KEYS.index(cur_out))
    out_box.setToolTip(
        "Physical quantity after deconvolution.  Use Pressure (Pa) for\n"
        "infrasound sensors \u2014 it deconvolves counts\u2192Pa directly without\n"
        "the 1/(i\u03c9) integration that Displacement would apply.")
    top_l.addWidget(out_box)

    top_l.addStretch()

    fetch_all_btn = QPushButton("Fetch Response(s) from FDSN…")
    fetch_all_btn.setFont(mono)
    fetch_all_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; "
        f"border:none; padding:3px 10px;")
    fetch_all_btn.setToolTip(
        "Fetch FDSN responses for every unique station/channel in the\n"
        "loaded dataset, spanning the full time extent of all loaded\n"
        "epochs (stations swap instruments — every epoch is covered).")
    top_l.addWidget(fetch_all_btn)

    load_btn = QPushButton("Load Response File…")
    load_btn.setFont(mono)
    load_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:3px 10px;")
    load_btn.setToolTip(
        "Load responses from a local file: StationXML, dataless SEED,\n"
        "RESP, XSEED, or SACPZ (IRIS dialect with full '*' headers).")
    top_l.addWidget(load_btn)
    outer.addWidget(top_w)

    # ── Amplitude plot ────────────────────────────────────────────────────────
    amp_pw = pg.PlotWidget(axisItems={'left': _LogAxisItem('left')})
    amp_pw.setBackground(theme.get('BG_CANVAS'))
    amp_pw.setMenuEnabled(False)
    amp_pw.setLogMode(x=True, y=True)
    amp_pw.setLabel('left',   'Gain (Counts/Unit)', color=theme.get('FG_DIM'), size='9pt')
    amp_pw.setLabel('bottom', 'Frequency', units='Hz', color=theme.get('FG_DIM'), size='9pt')
    amp_pw.hideAxis('top'); amp_pw.hideAxis('right')
    amp_pw.showGrid(x=True, y=True, alpha=0.18)
    for _s in ('left', 'bottom'):
        amp_pw.getAxis(_s).setPen(pg.mkPen(theme.get('BORDER')))
        amp_pw.getAxis(_s).setTextPen(pg.mkPen(theme.get('FG_DIM')))
        amp_pw.getAxis(_s).setStyle(tickFont=QFont("Arial", 12))
    _amp_curve = amp_pw.plot(pen=pg.mkPen(theme.get('RESP_AMP_CURVE'), width=1.3))
    outer.addWidget(amp_pw, stretch=3)

    # ── Phase plot ────────────────────────────────────────────────────────────
    phs_pw = pg.PlotWidget()
    phs_pw.setBackground(theme.get('BG_CANVAS'))
    phs_pw.setMenuEnabled(False)
    phs_pw.setLogMode(x=True, y=False)
    phs_pw.setLabel('left',   'Phase', units='°', color=theme.get('FG_DIM'), size='9pt')
    phs_pw.setLabel('bottom', 'Frequency', units='Hz', color=theme.get('FG_DIM'), size='9pt')
    phs_pw.hideAxis('top'); phs_pw.hideAxis('right')
    phs_pw.showGrid(x=True, y=True, alpha=0.18)
    for _s in ('left', 'bottom'):
        phs_pw.getAxis(_s).setPen(pg.mkPen(theme.get('BORDER')))
        phs_pw.getAxis(_s).setTextPen(pg.mkPen(theme.get('FG_DIM')))
        phs_pw.getAxis(_s).setStyle(tickFont=QFont("Arial", 12))
    _phs_curve = phs_pw.plot(pen=pg.mkPen(theme.get('RESP_PHASE_CURVE'), width=1.3))
    outer.addWidget(phs_pw, stretch=2)

    # ── Info label ────────────────────────────────────────────────────────────
    info_lbl = QLabel("")
    info_lbl.setFont(QFont("Arial", 12))
    info_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')}; "
        f"padding:2px 0px;")
    info_lbl.setWordWrap(True)
    outer.addWidget(info_lbl)

    # ── Infrasound sensitivity-only toggle (shown only when D channels present) ─
    _has_infra = any(
        len(tr.stats.channel) >= 2 and tr.stats.channel[1].upper() == 'D'
        for tr in _st.state["unique_traces"]
    )
    infra_w = QWidget()
    infra_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    infra_l = QHBoxLayout(infra_w)
    infra_l.setContentsMargins(0, 0, 0, 0)
    infra_l.setSpacing(6)
    infra_cb = QCheckBox(
        "Infrasound (D channels): sensitivity only  —  uncheck for full pole-zero decon")
    infra_cb.setChecked(_st.state.get("infra_sensitivity_only", True))
    infra_cb.setFont(QFont("Arial", 11))
    infra_cb.setStyleSheet(
        f"color:{theme.get('WARNING')}; background:{theme.get('BG_PANEL')};")
    infra_cb.setToolTip(
        "Checked: divide D (pressure) channels by the overall sensitivity\n"
        "only \u2014 flat in the passband, robust when pole-zero stages are\n"
        "missing or suspect.  Unchecked: full frequency-domain\n"
        "deconvolution of the pole-zero response.")
    infra_l.addWidget(infra_cb)
    infra_l.addStretch()
    infra_w.setVisible(_has_infra)
    outer.addWidget(infra_w)

    # ── Bottom row: Remove Response | Restore Raw | Close ────────────────────
    bot_w = QWidget()
    bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w)
    bot_l.setContentsMargins(0, 4, 0, 0)
    bot_l.setSpacing(8)

    all_cb = QCheckBox("All stations")
    all_cb.setFont(QFont("Arial", 11))
    all_cb.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    all_cb.setToolTip(
        "Checked: Remove Response / Restore Raw act on every loaded\n"
        "station — or, if lanes are selected on the canvas, only on the\n"
        "selected traces' stations.  Stations with no response in the\n"
        "loaded inventory are skipped and listed in the status bar.\n"
        "Unchecked: only the station selected in the Channel box.")
    bot_l.addWidget(all_cb)

    bot_l.addStretch()

    rem_btn = QPushButton("Remove Response")
    rem_btn.setFont(mono)
    rem_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')}; "
        f"color:{theme.fg_for(theme.get('SUCCESS'))}; "
        f"border:none; padding:4px 16px;")
    rem_btn.setToolTip(
        "Deconvolve the instrument response from all traces.\n"
        "Waveforms will be in physical units (Pa, m/s, etc.).")
    bot_l.addWidget(rem_btn)

    raw_btn = QPushButton("Restore Raw")
    raw_btn.setFont(mono)
    raw_btn.setStyleSheet(
        f"background:{theme.get('FG_DISABLED')}; "
        f"color:{theme.fg_for(theme.get('FG_DISABLED'))}; "
        f"border:none; padding:4px 16px;")
    raw_btn.setToolTip("Revert traces to raw instrument counts.")
    bot_l.addWidget(raw_btn)

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # ── Callbacks ─────────────────────────────────────────────────────────────
    def _current_entry():
        idx = sta_box.currentIndex()
        ents = _entries[0]
        return ents[idx] if 0 <= idx < len(ents) else None

    def _update_plot():
        tr = _current_tr()
        if tr is None:
            info_lbl.setText(
                "No data loaded — load traces, or use 'Load Response "
                "File…' to inspect responses.")
            _amp_curve.setData([], [])
            _phs_curve.setData([], [])
            return
        out_key   = _OUT_KEYS[out_box.currentIndex()]
        evalresp_key = _OUT_EVALRESP[out_key]
        freqs, gain, phase, errmsg = _compute_response(tr, evalresp_key)
        if freqs is None:
            _amp_curve.setData([], [])
            _phs_curve.setData([], [])
            if errmsg == "no_inventory":
                info_lbl.setText(
                    f"{tr.id}  ·  No inventory loaded.  "
                    "Use 'Fetch Response(s) from FDSN…' or 'Load Response File…'."
                )
            elif errmsg == "not_in_inventory":
                info_lbl.setText(
                    f"{tr.id}  ·  Not found in loaded inventory.  "
                    "Try 'Fetch Response(s) from FDSN…'."
                )
            elif errmsg and errmsg.startswith("no_stages"):
                info_lbl.setText(
                    f"{tr.id}  ·  Inventory has coordinates only (no response stages).  "
                    "Click 'Fetch Response(s) from FDSN…' to retrieve the full response."
                )
            else:
                info_lbl.setText(
                    f"{tr.id}  ·  Response unavailable: {errmsg}"
                )
            return
        _amp_curve.setData(freqs, gain)
        _phs_curve.setData(freqs, phase)
        unit_hint = " (Pa)" if out_key == "PRESSURE" else ""
        ent = _current_entry()
        note = _coverage_note(ent) if ent else ""
        info_lbl.setText(
            f"{tr.id}  ·  output: {out_key}{unit_hint}  ·  "
            f"{freqs[0]:.4f} – {freqs[-1]:.1f} Hz  ·  "
            f"sensitivity: {gain.max():.4g} counts/unit"
            + (f"\n{note}" if note else "")
        )

    def _sta_has_response(sta, traces, inv):
        """True if the loaded inventory carries a usable response (stages or
        at least an overall sensitivity) for ANY loaded channel of `sta`."""
        if inv is None:
            return False
        for t in traces:
            if t.stats.station != sta:
                continue
            try:
                sel = inv.select(network=t.stats.network, station=sta,
                                 channel=t.stats.channel)
                for n in sel:
                    for s in n:
                        for c in s:
                            r = c.response
                            if r is not None and (
                                    r.response_stages
                                    or r.instrument_sensitivity is not None):
                                return True
            except Exception as e:
                _dbg(2, f"response_dialog._sta_has_response: {e}")
        return False

    def _do_apply(enable):
        """Shared logic for Remove Response / Restore Raw — operates on the
        SELECTED station, or (with 'All stations' checked) on every loaded
        station.  Canvas selection wins: if lanes are selected in the
        viewer, 'All stations' targets only those.  Stations with no
        available response are skipped; stations whose state is already
        as requested are left alone so their caches survive."""
        from ..dsp import slot_id, slots_for_station

        traces = _st.state["unique_traces"]
        if not traces:
            return
        sel_note = ""
        if all_cb.isChecked():
            vsel = _st.state.get("selected_traces") or set()
            if vsel:
                stations = sorted({t.stats.station for t in traces
                                   if slot_id(t) in vsel})
                sel_note = " (canvas selection)"
            else:
                stations = sorted({t.stats.station for t in traces})
        else:
            tr = _current_tr()
            if tr is None:
                return
            stations = [tr.stats.station]

        # Pre-check response availability so a station with no response is
        # never armed — it would silently fall back to raw counts alongside
        # physical-unit traces.
        skipped = []
        if enable:
            inv = _st._inventory[0]
            avail = []
            for s in stations:
                (avail if _sta_has_response(s, traces, inv)
                 else skipped).append(s)
            stations = avail
            if not stations:
                info_lbl.setText(
                    "No responses available for the selected station(s).  "
                    "Use 'Fetch Response(s) from FDSN…' or 'Load Response File…'.")
                return

        out_key     = _OUT_KEYS[out_box.currentIndex()]
        out_changed = (_st.state.get("resp_output_display") != out_key)
        _st.state["resp_output"]         = _OUT_EVALRESP[out_key]
        _st.state["resp_output_display"] = out_key

        resp_stas = _st.state.setdefault("resp_stas", set())
        # Only stations whose armed/disarmed state actually flips get their
        # caches invalidated — re-clicking with 45 stations already ON to
        # pick up one newly-fetched response must NOT re-deconvolve the 45
        # (the cache key already reflects their state; an output change
        # flows through the key too, no manual invalidation needed).
        changed = []
        for sta in stations:
            if enable:
                if sta not in resp_stas:
                    resp_stas.add(sta)   # station-keyed (same instrument for all slots)
                    changed.append(sta)
            else:
                if sta in resp_stas:
                    resp_stas.discard(sta)
                    # Clear resp_peaks for ALL slots of this station
                    for _sid in slots_for_station(sta):
                        _st._resp_peaks.pop(_sid, None)
                    changed.append(sta)

        # Global flag: True whenever any station has response removal active
        _st.state["remove_response"] = bool(resp_stas)

        from ..plot.canvas import redraw, set_status
        if not changed and not out_changed:
            set_status(
                f"Response removal already "
                f"{'ON' if enable else 'OFF'} for "
                f"{len(stations)} station(s){sel_note}  ·  nothing to do")
            return

        # Invalidate cache entries for ALL slots of changed stations so
        # they reprocess with the new response state.
        _affected_sids = {sid for sta in changed
                          for sid in slots_for_station(sta)}
        if _affected_sids:
            _st.state["cache"] = {k: v for k, v in _st.state["cache"].items()
                                   if k[0] not in _affected_sids}
        # Re-arm the pending scale flag so the last normalization mode is
        # reapplied once the traces re-cache — counts vs physical units
        # differ by orders of magnitude, so without this the trace comes
        # back microscopic or blown far off-lane.
        if _st.state.get("_last_scale_mode") == "relative":
            _st.state["_pending_scale_waveforms"] = True
        else:
            _st.state["_pending_equalize_waveforms"] = True
        redraw()
        if len(stations) == 1 and not skipped:
            who = stations[0]
        else:
            who = f"{len(stations)} station(s)"
        who += sel_note
        if changed and len(changed) != len(stations):
            who += f"  ·  {len(changed)} changed"
        if enable:
            msg = f"Response removal ON  ·  {who}  ·  output: {out_key}"
            if skipped:
                msg += (f"  ·  skipped (no response): "
                        f"{', '.join(sorted(skipped))}")
        else:
            msg = f"Response removal OFF  ·  {who}  ·  showing raw counts"
        set_status(msg)
        if skipped:
            info_lbl.setText("Skipped — no response available: "
                             + ", ".join(sorted(skipped)))

    def _apply():      # "Remove Response" button
        _do_apply(True)

    def _restore_raw():  # "Restore Raw" button
        _do_apply(False)

    def _load_resp():
        fnames, _ = QFileDialog.getOpenFileNames(
            dlg,
            "Load response file(s)", "",
            "Response files (*.xml *.XML *.dataless *.seed *.resp "
            "*.pz *.pzs *.sacpz);;All files (*)"
        )
        if not fnames:
            return
        from ..plot.canvas import set_status
        from ..dsp import merge_inventory as _mi
        n_ch, notes, errors = 0, [], []
        for fname in fnames:
            try:
                # Content sniff: SACPZ files carry 'ZEROS n' / 'POLES n'
                # lines — ObsPy's read_inventory cannot auto-detect them.
                is_sacpz = False
                try:
                    with open(fname, "r", errors="replace") as fh:
                        for i, line in enumerate(fh):
                            if i > 400:
                                break
                            if re.match(r"^\s*(ZEROS|POLES)\s+\d+\s*$",
                                        line, re.IGNORECASE):
                                is_sacpz = True
                                break
                except Exception as e:
                    _dbg(2, f"response_dialog sacpz sniff: {e}")
                if is_sacpz:
                    from ..analysis.sacpz import read_sacpz
                    inv, nn = read_sacpz(fname)
                    notes.extend(nn)
                else:
                    # Auto-detect StationXML / dataless SEED / RESP / XSEED.
                    from obspy import read_inventory as _ri
                    inv = _ri(fname)
                _st._inventory[0] = _mi(_st._inventory[0], inv)
                n_ch += sum(len(s.channels) for n in inv for s in n)
            except Exception as exc:
                # Detailed rejection reasons (e.g. SACPZ line-numbered
                # problems) stay visible — never a silent failure.
                errors.append(f"{os.path.basename(fname)}: {exc}")
        # orientation/depth into sitechan, same as an FDSN response fetch
        try:
            if _st._db[0] is not None and _st._inventory[0] is not None:
                _chg = _st._db[0].fill_sitechan_from_inventory(
                    _st._inventory[0], _st.state.get("unique_traces") or [])
                if _chg:
                    print(f"  [RESP] sitechan: {len(_chg)} row(s) updated "
                          f"from loaded response(s)")
        except Exception as exc:
            print(f"  [RESP] sitechan orientation fill failed: {exc}")
        _rebuild_channel_box()
        _update_plot()
        n_ok = len(fnames) - len(errors)
        msg = f"Loaded {n_ok} response file(s)  ·  {n_ch} channel(s)"
        if notes:
            msg += f"  ·  {len(notes)} assumption(s), see dialog"
        if errors:
            msg += f"  ·  {len(errors)} rejected, see dialog"
        extra = []
        if notes:
            extra.append("Loaded with assumptions — " + "; ".join(notes))
        if errors:
            extra.append("Rejected — " + ";  ".join(errors))
        if extra:
            info_lbl.setText("\n".join(extra))
        set_status(msg)

    def _fetch_all_fdsn():
        """Bulk-fetch responses for every unique net/sta/chan in the loaded dataset."""
        traces = list(_st.state.get("unique_traces", []))   # snapshot for worker
        if not traces:
            info_lbl.setText("No traces loaded.")
            return

        # Group by (network, channel) → set of stations, tracking each
        # group's full time span — stations swap instruments, so the query
        # must cover every loaded epoch, not just one day (a one-day window
        # returned a single response epoch and PSD all-epochs response
        # removal failed for traces from every other epoch).
        from collections import defaultdict
        groups = defaultdict(set)
        spans  = {}
        for tr in traces:
            k = (tr.stats.network, tr.stats.channel)
            groups[k].add(tr.stats.station)
            _e0, _e1 = tr.stats.starttime, tr.stats.endtime
            if k in spans:
                spans[k] = (min(spans[k][0], _e0), max(spans[k][1], _e1))
            else:
                spans[k] = (_e0, _e1)

        fetch_all_btn.setEnabled(False)
        info_lbl.setText(f"Fetching responses for {len(traces)} channel(s) from EarthScope…")

        def _worker():
            s       = _sigs_ref()
            total   = 0
            errors  = []
            combined_inv = None
            try:
                client = make_fdsn_client("EARTHSCOPE", timeout=60)
                for (net, chan), stas in groups.items():
                    sta_str = ",".join(sorted(stas))
                    try:
                        inv_r = client.get_stations(
                            network=net,
                            station=sta_str,
                            location="*",
                            channel=chan,
                            starttime=spans[(net, chan)][0],
                            endtime=spans[(net, chan)][1],
                            level="response",
                        )
                        n_ch = sum(len(s2.channels) for n2 in inv_r for s2 in n2)
                        total += n_ch
                        from ..dsp import merge_inventory as _mi
                        combined_inv = _mi(combined_inv, inv_r)
                    except Exception as exc:
                        errors.append(f"{net}.*.{chan}: {exc}")
            except Exception as exc:
                errors.append(str(exc))
            finally:
                # Beam refstas (I53US…) are reference points no data center
                # serves — synthesize their responses from the fetched
                # elements before merging into the session inventory.
                notes = _synthesize_missing_responses(combined_inv, traces)
                if combined_inv is not None and s:
                    s.inv_loaded.emit(combined_inv)
                msg = f"Fetched {total} channel response(s)"
                if notes:
                    msg += f"  ·  synthesized: {'; '.join(notes)}"
                if errors:
                    msg += f"  ·  {len(errors)} error(s): {errors[0]}"
                if s:
                    s.status.emit(msg)
                s2 = _sigs_ref()
                if s2:
                    s2.refresh.connect(_after_fetch_all)

        _all_done = [False]

        def _after_fetch_all():
            if _all_done[0]:
                return
            _all_done[0] = True
            try:
                s = _sigs_ref()
                if s: s.refresh.disconnect(_after_fetch_all)
            except Exception as e:
                _dbg(2, f"dialogs.response_dialog._after_fetch_all swallowed: {e}")
            fetch_all_btn.setEnabled(True)
            _rebuild_channel_box()
            _update_plot()

        QTimer.singleShot(5000, _after_fetch_all)
        threading.Thread(target=_worker, daemon=True).start()

    def _auto_set_output():
        """Set Output combo to match the selected channel type."""
        tr   = _current_tr()
        chan = tr.stats.channel if tr is not None else ""
        from ..constants import is_pressure_chan
        is_infra = is_pressure_chan(chan)
        target = "PRESSURE" if is_infra else "VEL"
        if target in _OUT_KEYS:
            out_box.blockSignals(True)
            out_box.setCurrentIndex(_OUT_KEYS.index(target))
            out_box.blockSignals(False)

    # Set output before wiring so the initial _update_plot sees the right key
    _auto_set_output()

    def _on_infra_toggle(checked):
        _st.state["infra_sensitivity_only"] = bool(checked)
        # Invalidate cache so process_trace re-runs: flush all and let the
        # redraw repopulate
        _st.state["cache"] = {}
        if _st.state.get("remove_response"):
            # Amplitudes change by the sensitivity factor — renormalize
            if _st.state.get("_last_scale_mode") == "relative":
                _st.state["_pending_scale_waveforms"] = True
            else:
                _st.state["_pending_equalize_waveforms"] = True
            from ..plot.canvas import redraw
            redraw()

    infra_cb.stateChanged.connect(_on_infra_toggle)
    sta_box.currentIndexChanged.connect(lambda _: (_auto_set_output(), _update_plot()))
    out_box.currentIndexChanged.connect(lambda _: _update_plot())
    rem_btn.clicked.connect(_apply)
    raw_btn.clicked.connect(_restore_raw)
    load_btn.clicked.connect(_load_resp)
    fetch_all_btn.clicked.connect(_fetch_all_fdsn)

    # Defer initial plot until after the dialog is visible — avoids blocking
    # the GUI thread with a large evalresp computation before the window paints.
    QTimer.singleShot(0, _update_plot)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
