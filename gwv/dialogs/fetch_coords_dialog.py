# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/fetch_coords_dialog.py — Fetch Missing Coordinates.

For loaded traces whose SAC headers lack stla/stlo and that have no site
row in the DB: query the FDSN Federator (routing service — knows which
datacenter holds each network) with NET.STA and the trace time window,
show the resolved coordinates for per-row approval, and write approved
rows as proper CSS site + sitechan rows (StationXML epochs honored).
Already-loaded traces get their headers backfilled immediately.

Nothing is written without explicit user approval of the actual values.
"""
from gwv.constants import dbg as _dbg
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .. import state as _st
from .. import theme


def _missing_coord_stations() -> dict:
    """(net, sta) → {'chans': set, 't0': min, 't1': max} for loaded traces
    with no stla/stlo in the header AND no site row in the DB."""
    db = _st._db[0]
    out = {}
    for tr in _st.state.get("unique_traces", []):
        sac = getattr(tr.stats, 'sac', None) or {}
        stla = sac.get('stla', -12345)
        if stla != -12345 and stla is not None:
            continue
        sta = tr.stats.station
        t0 = float(tr.stats.starttime)
        # DB site row already covers it? (epoch-aware)
        if db is not None:
            try:
                if db.get_site(sta, t0):
                    continue
            except Exception:
                pass
        net = (tr.stats.network or '').strip()
        key = (net, sta)
        e = out.setdefault(key, {'chans': set(), 't0': t0,
                                 't1': float(tr.stats.endtime)})
        e['chans'].add(tr.stats.channel)
        e['t0'] = min(e['t0'], t0)
        e['t1'] = max(e['t1'], float(tr.stats.endtime))
    return out


def _query_fdsn(missing: dict, status_fn=print) -> tuple:
    """Resolve *missing* {(net, sta): {...}} via the FDSN Federator, falling
    back to EARTHSCOPE (IRIS).  Returns (inventory_or_None, source_name,
    error_str_or_None)."""
    from obspy import UTCDateTime
    nets = ",".join(sorted({n for n, _ in missing if n})) or "*"
    stas = ",".join(sorted({s for _, s in missing}))
    t0 = UTCDateTime(min(e['t0'] for e in missing.values()))
    t1 = UTCDateTime(max(e['t1'] for e in missing.values()))
    kwargs = dict(network=nets, station=stas, channel="*",
                  starttime=t0, endtime=t1, level="channel")

    status_fn(f"  fetch coords: querying federator  net={nets}  sta={stas}")
    try:
        from obspy.clients.fdsn import RoutingClient
        inv = RoutingClient("iris-federator").get_stations(**kwargs)
        if inv and len(inv.networks):
            return inv, "iris-federator", None
    except Exception as e:
        status_fn(f"  fetch coords: federator failed ({e}) — "
                  "falling back to EARTHSCOPE")
    try:
        from ..datasources.fdsn_client import make_fdsn_client
        inv = make_fdsn_client("EARTHSCOPE", timeout=20).get_stations(**kwargs)
        if inv and len(inv.networks):
            return inv, "EARTHSCOPE", None
    except Exception as e:
        return None, "", str(e)
    return None, "", "no matching stations at any datacenter"


def _resolve_rows(missing: dict, inv, source: str) -> tuple:
    """Match the returned inventory back to the requested stations.
    Returns (found_rows, not_found_keys).  found_rows carry the CSS
    site/sitechan dicts (epochs from StationXML) plus display fields."""
    from ..analysis.metadata import inventory_to_css_rows
    css = inventory_to_css_rows(inv)
    site_by_sta = {}
    for r in css['site']:
        site_by_sta.setdefault(r['sta'], []).append(r)
    net_by_sta = {s.code: n.code for n in inv.networks for s in n.stations}

    found, not_found = [], []
    for (net, sta), e in sorted(missing.items()):
        rows = site_by_sta.get(sta)
        if not rows:
            not_found.append((net, sta))
            continue
        # NET check when the header has one — refuse a wrong-network match
        r_net = net_by_sta.get(sta, '')
        if net and r_net and net != r_net:
            not_found.append((net, sta))
            continue
        found.append({
            'net':      r_net or net,
            'sta':      sta,
            'site':     rows,                       # all epochs returned
            'sitechan': [c for c in css['sitechan'] if c['sta'] == sta],
            'lat':      rows[0]['lat'],
            'lon':      rows[0]['lon'],
            'elev':     rows[0]['elev'],
            'source':   source,
            'key':      (net, sta),
        })
    return found, not_found


def _query_cross_network(missing: dict, status_fn=print) -> list:
    """Station-code-only fallback for stations the exact-network query
    missed (e.g. IMS 'IM' data whose public metadata lives under AU/GT/
    GE/IU/GR...).  Queries BOTH the federator and EARTHSCOPE — each holds
    stations the other misses — and returns [(inventory, source), ...]."""
    from obspy import UTCDateTime
    stas = ",".join(sorted({s for _, s in missing}))
    t0 = UTCDateTime(min(e['t0'] for e in missing.values()))
    t1 = UTCDateTime(max(e['t1'] for e in missing.values()))
    kwargs = dict(network="*", station=stas, channel="*",
                  starttime=t0, endtime=t1, level="channel")
    status_fn(f"  fetch coords: cross-network fallback  sta={stas}")
    out = []
    try:
        from obspy.clients.fdsn import RoutingClient
        inv = RoutingClient("iris-federator").get_stations(**kwargs)
        if inv and len(inv.networks):
            out.append((inv, "iris-federator"))
    except Exception as e:
        status_fn(f"  fetch coords: federator cross-net failed ({e})")
    try:
        from ..datasources.fdsn_client import make_fdsn_client
        inv = make_fdsn_client("EARTHSCOPE", timeout=20).get_stations(**kwargs)
        if inv and len(inv.networks):
            out.append((inv, "EARTHSCOPE"))
    except Exception as e:
        status_fn(f"  fetch coords: EARTHSCOPE cross-net failed ({e})")
    return out


# Synthetic / test networks that must never be offered as a real identity
_EXCLUDE_NETS = {'SY'}


def _resolve_cross_rows(missing: dict, invs: list) -> list:
    """Cross-network candidates for stations the exact-net pass missed.
    One row per (station, candidate network) — the same code can exist in
    several networks (AS14 is AU in Australia AND UU in Utah), so every
    candidate is shown UNCHECKED with an 'IM→GT' style network label and
    the analyst decides which identity is right."""
    from ..analysis.metadata import inventory_to_css_rows
    found = []
    seen = set()   # (sta, candidate_net) dedupe across sources
    for (net, sta), e in sorted(missing.items()):
        for inv, source in invs:
            for nw_code in sorted({n.code for n in inv.networks
                                   for s in n.stations if s.code == sta}):
                if nw_code in _EXCLUDE_NETS or nw_code == net:
                    continue
                if (sta, nw_code) in seen:
                    continue
                seen.add((sta, nw_code))
                try:
                    sub = inv.select(network=nw_code, station=sta)
                    css = inventory_to_css_rows(sub)
                except Exception as ex:
                    _dbg(1, f"fetch_coords cross resolve {nw_code}.{sta} "
                            f"swallowed: {ex}")
                    continue
                rows = [r for r in css['site'] if r['sta'] == sta]
                if not rows:
                    continue
                found.append({
                    'net':      f"{net}\u2192{nw_code}" if net else nw_code,
                    'sta':      sta,
                    'site':     rows,
                    'sitechan': [c for c in css['sitechan']
                                 if c['sta'] == sta],
                    'lat':      rows[0]['lat'],
                    'lon':      rows[0]['lon'],
                    'elev':     rows[0]['elev'],
                    'source':   source,
                    'key':      (net, sta),
                    'cross':    True,
                })
    return found


def fetch_missing_coords_dialog():
    """Data ▸ Fetch Missing Coordinates… — the full flow."""
    from ..plot.canvas import set_status
    win = _st.main_window[0]

    missing = _missing_coord_stations()
    if not missing:
        QMessageBox.information(
            win, "Fetch Missing Coordinates",
            "All loaded stations already have coordinates.")
        return

    set_status(f"Querying FDSN for {len(missing)} station(s)…")
    inv, source, err = _query_fdsn(missing)
    if inv is not None:
        found, not_found = _resolve_rows(missing, inv, source)
    else:
        found, not_found = [], sorted(missing)

    # Cross-network fallback: the same station code often lives under a
    # different public network (IMS 'IM' data → AU/GT/GE/IU/GR metadata).
    if not_found:
        set_status(f"Cross-network lookup for {len(not_found)} station(s)…")
        sub = {k: missing[k] for k in not_found}
        cross = _resolve_cross_rows(sub, _query_cross_network(sub))
        if cross:
            found.extend(cross)
            resolved = {r['key'] for r in cross}
            not_found = [k for k in not_found if k not in resolved]

    if not found:
        QMessageBox.warning(
            win, "Fetch Missing Coordinates",
            "No requested station was found"
            + (f" ({err})" if err else "") + ":\n  " +
            "\n  ".join(f"{n or '?'}.{s}" for n, s in not_found))
        set_status("Coordinate lookup: no matches")
        return

    approved = _approval_dialog(win, found, not_found)
    if not approved:
        set_status("Coordinate fetch cancelled")
        return
    _write_approved(approved)


def _approval_dialog(win, found: list, not_found: list):
    """Show resolved coordinates with per-row checkboxes.  Returns the
    approved subset of *found*, or None on cancel."""
    dlg = QDialog(win)
    dlg.setWindowTitle("Fetch Missing Coordinates — review")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    v = QVBoxLayout(dlg)

    hdr = QLabel("Approve the station coordinates to import as CSS "
                 "site/sitechan rows.  Nothing is written for unchecked rows.")
    hdr.setFont(QFont("Arial", 11))
    v.addWidget(hdr)
    if any(r.get('cross') for r in found):
        note = QLabel(
            "\u2192 rows were found under a DIFFERENT network than your "
            "data's header (e.g. IM\u2192GT).  The same station code can "
            "exist at unrelated sites, so verify before checking — at most "
            "one identity per station.")
        note.setFont(QFont("Arial", 11))
        note.setStyleSheet(f"color:{theme.get('WARNING')};")
        note.setWordWrap(True)
        v.addWidget(note)

    cols = ["", "Net", "Sta", "Lat", "Lon", "Elev (km)", "Epochs", "Source"]
    tbl = QTableWidget(len(found) + len(not_found), len(cols))
    tbl.setHorizontalHeaderLabels(cols)
    tbl.verticalHeader().setVisible(False)
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.get('FG_TEXT')}; }}")
    for i, r in enumerate(found):
        chk = QTableWidgetItem()
        chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable
                     | Qt.ItemFlag.ItemIsEnabled)
        # Cross-network identities are a judgment call — never pre-checked
        chk.setCheckState(Qt.CheckState.Unchecked if r.get('cross')
                          else Qt.CheckState.Checked)
        tbl.setItem(i, 0, chk)
        _epochs = ", ".join(f"{s['ondate']}–{s['offdate']}"
                            for s in r['site'])
        for j, val in enumerate([r['net'], r['sta'], f"{r['lat']:.4f}",
                                 f"{r['lon']:.4f}", f"{r['elev']:.3f}",
                                 _epochs, r['source']], start=1):
            it = QTableWidgetItem(str(val))
            it.setFlags(Qt.ItemFlag.ItemIsEnabled)
            tbl.setItem(i, j, it)
    for k, (net, sta) in enumerate(not_found):
        i = len(found) + k
        for j, val in enumerate(["", net or "?", sta, "not found", "", "",
                                 "", ""]):
            it = QTableWidgetItem(str(val))
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            tbl.setItem(i, j, it)
    tbl.resizeColumnsToContents()

    # Radio-like exclusivity: one identity per station code (an ambiguous
    # code like AS14 offers AU and UU rows — checking one unchecks the rest)
    _guard = [False]

    def _exclusive(item):
        if _guard[0] or item.column() != 0:
            return
        if item.checkState() != Qt.CheckState.Checked:
            return
        row = item.row()
        if row >= len(found):
            return
        sta = found[row]['sta']
        _guard[0] = True
        try:
            for i2, r2 in enumerate(found):
                if i2 != row and r2['sta'] == sta:
                    tbl.item(i2, 0).setCheckState(Qt.CheckState.Unchecked)
        finally:
            _guard[0] = False
    tbl.itemChanged.connect(_exclusive)
    v.addWidget(tbl)

    def _set_all(check: bool):
        """All/None.  'All' honors one-identity-per-station: only the
        first candidate row of each station code gets checked."""
        _guard[0] = True
        try:
            seen_sta = set()
            for i2, r2 in enumerate(found):
                if check and r2['sta'] not in seen_sta:
                    seen_sta.add(r2['sta'])
                    tbl.item(i2, 0).setCheckState(Qt.CheckState.Checked)
                else:
                    tbl.item(i2, 0).setCheckState(Qt.CheckState.Unchecked)
        finally:
            _guard[0] = False

    btns = QHBoxLayout()
    all_btn = QPushButton("All")
    none_btn = QPushButton("None")
    all_btn.setToolTip("Check every station (first identity when a code "
                       "was found under more than one network).")
    all_btn.clicked.connect(lambda: _set_all(True))
    none_btn.clicked.connect(lambda: _set_all(False))
    btns.addWidget(all_btn); btns.addWidget(none_btn)
    btns.addStretch(1)
    ok = QPushButton("Import Checked")
    ca = QPushButton("Cancel")
    ok.clicked.connect(dlg.accept)
    ca.clicked.connect(dlg.reject)
    btns.addWidget(ok); btns.addWidget(ca)
    v.addLayout(btns)
    dlg.resize(720, 340)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    return [r for i, r in enumerate(found)
            if tbl.item(i, 0).checkState() == Qt.CheckState.Checked]


def _write_approved(approved: list):
    """Write approved rows to site/sitechan, backfill loaded traces,
    refresh map."""
    from ..plot.canvas import set_status
    db = _st._db[0]
    site_rows, sc_rows = [], []
    for r in approved:
        site_rows.extend(r['site'])
        sc_rows.extend(r['sitechan'])
    try:
        db.import_site(site_rows, insert_only=True)
        db.import_sitechan(sc_rows, insert_only=True)
        db.fill_chanids()          # link existing waveforms / picks
    except Exception as e:
        QMessageBox.critical(_st.main_window[0], "Import error", str(e))
        return

    # Backfill headers of already-loaded traces, then refresh the map
    try:
        from ..trace_io import _restore_sac_coords_from_db
        _restore_sac_coords_from_db(_st.state.get("unique_traces", []))
    except Exception as e:
        _dbg(1, f"fetch_coords backfill swallowed: {e}")
    # Lane labels (dist/baz in the info ruler) read the headers live —
    # refresh so the new coordinates show without a manual redraw
    try:
        from ..plot.canvas import _update_info_ruler
        _update_info_ruler()
    except Exception as e:
        _dbg(1, f"fetch_coords ruler refresh swallowed: {e}")
    try:
        from .map_dialog import update_map
        update_map()
    except Exception as e:
        _dbg(1, f"fetch_coords map refresh swallowed: {e}")
    set_status(f"Imported coordinates for {len(approved)} station(s): "
               + ", ".join(f"{r['net']}.{r['sta']}" for r in approved))


# ── Post-load prompt (called from _finish_load) ──────────────────────────────

_DECLINED = [set()]   # (net, sta) sets the user said "No" to this session


def maybe_prompt_fetch_coords():
    """After a load: if stations lack coordinates, offer the lookup once.
    A declined station set is remembered for the session."""
    missing = _missing_coord_stations()
    if not missing:
        return
    keys = frozenset(missing)
    if keys <= _DECLINED[0]:
        return   # already declined these exact stations this session
    win = _st.main_window[0]
    r = QMessageBox.question(
        win, "Missing coordinates",
        f"{len(missing)} loaded station(s) have no coordinates.\n"
        "Look them up online (FDSN Federator)?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    if r == QMessageBox.StandardButton.Yes:
        fetch_missing_coords_dialog()
    else:
        _DECLINED[0] |= keys
