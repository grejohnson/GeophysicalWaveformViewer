# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/location_dialog.py — Event location dialog.

Provides pick association, method selection, and iterative event location.
Results are previewed before the user commits via Accept.
"""
import threading

from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt, QTimer

from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..signals import _sigs_ref, connect_until_closed


def _az_of(p) -> float:
    """arrival.azimuth as a float, -1.0 (CSS null) when absent — 0.0° (due
    north) is a real bearing, so never `or -1.0`."""
    a = p.get('azimuth')
    try:
        return -1.0 if a is None else float(a)
    except (TypeError, ValueError):
        return -1.0


def _num(v, null: float) -> float:
    """Stored numeric column → float, *null* only when absent (None or
    unparseable) — a real 0.0 (due north, zero residual) is kept."""
    try:
        return null if v is None else float(v)
    except (TypeError, ValueError):
        return null


def _delaz_of(p) -> float:
    d = p.get('delaz')
    try:
        return -1.0 if d is None else float(d)
    except (TypeError, ValueError):
        return -1.0


def _auto_seed_from_earliest(picks, stations):
    """Seed from the earliest-arrival station's coordinates."""
    best_pick = None
    for p in picks:
        sta = p.get('sta', '').strip()
        if sta in stations and (best_pick is None or p['time'] < best_pick['time']):
            best_pick = p
    if best_pick is None:
        return None
    sta = best_pick['sta'].strip()
    s = stations[sta]
    return {
        'lat': s['lat'], 'lon': s['lon'], 'depth': 0.0,
        'time': best_pick['time'] - 5.0,   # rough offset for near-source
        '_source': f"earliest arrival ({sta})",
    }


def _auto_seed_from_fk(picks, stations, db):
    """Seed from FK back-azimuth intersection if 2+ arrays have azimuths."""
    if db is None or not callable(getattr(db, 'get_all_arrivals', None)):
        return None
    # Collect arrivals with valid azimuth (from FK Accept)
    fk_arrivals = []
    try:
        all_arr = db.get_all_arrivals()
        for arr in all_arr:
            az = arr.get('azimuth')
            az = -1.0 if az is None else float(az)     # 0.0° is a bearing
            sta = str(arr.get('sta', '')).strip()
            if az >= 0 and sta in stations:
                fk_arrivals.append({
                    'sta': sta, 'azimuth': float(az),
                    'lat': stations[sta]['lat'],
                    'lon': stations[sta]['lon'],
                    'time': float(arr.get('time', 0)),
                    'chan': str(arr.get('chan', '')).strip(),
                })
    except Exception:
        return None

    if len(fk_arrivals) < 2:
        return None

    # Great-circle intersection of two back-azimuth lines
    from obspy.geodetics.base import gps2dist_azimuth

    a1 = fk_arrivals[0]
    a2 = fk_arrivals[1]

    # Project along back-azimuth from each station to find intersection
    # Use a simple forward-projection + closest-approach method
    best_lat = best_lon = None
    min_miss = 1e30

    for dist_km in range(50, 5000, 50):
        # Forward from station 1 along its back-azimuth
        import math
        baz1 = math.radians(a1['azimuth'])
        lat1 = a1['lat'] + (dist_km / 111.195) * math.cos(baz1)
        lon1 = a1['lon'] + (dist_km / 111.195) * math.sin(baz1) / math.cos(math.radians(a1['lat']))

        # Distance from this point to station 2's back-azimuth line
        d2, az2_to_pt, _ = gps2dist_azimuth(a2['lat'], a2['lon'], lat1, lon1)
        # Angular difference between az to point and the FK azimuth
        ang_diff = abs(((az2_to_pt - a2['azimuth'] + 180) % 360) - 180)
        miss = (d2 / 1000.0) * math.sin(math.radians(min(ang_diff, 180)))

        if abs(miss) < min_miss:
            min_miss = abs(miss)
            best_lat = lat1
            best_lon = lon1

    if best_lat is None:
        return None

    # Origin time: earliest FK arrival minus travel time estimate.
    # Use channel type to pick seismic vs infrasound velocity.
    earliest = min(fk_arrivals, key=lambda a: a['time'])
    d_m, _, _ = gps2dist_azimuth(best_lat, best_lon,
                                  earliest['lat'], earliest['lon'])
    d_km = d_m / 1000.0
    # Check if the earliest arrival's channel is infrasound
    _e_chan = str(earliest.get('chan', '')).strip()
    from ..dsp import _is_infrasound_channel
    if _is_infrasound_channel(_e_chan):
        t_est = d_km / 0.310           # infrasound celerity ~310 m/s
    else:
        t_est = d_km / 6.0             # seismic P ~6 km/s
    return {
        'lat': best_lat, 'lon': best_lon, 'depth': 0.0,
        'time': earliest['time'] - t_est,
        '_source': f"FK baz intersection ({a1['sta']}+{a2['sta']})",
    }


def location_dialog():
    """Open the Location dialog."""
    if not _st.state["unique_traces"]:
        from ..plot.canvas import set_status
        set_status("Load data before opening Location dialog.")
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Event Location")
    dlg.resize(700, 650)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)

    mono = QFont("Arial", 12)

    def _lbl(text):
        l = QLabel(text)
        l.setFont(mono)
        l.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
        return l

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(5)

    # ── Method row ────────────────────────────────────────────────────────────
    meth_w = QWidget(); meth_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    meth_l = QHBoxLayout(meth_w)
    meth_l.setContentsMargins(0, 0, 0, 0); meth_l.setSpacing(6)

    meth_l.addWidget(_lbl("Method:"))
    from ..location import all_locators
    _locators = all_locators()
    method_combo = QComboBox()
    method_combo.setFont(mono)
    method_combo.setStyleSheet(
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")
    for loc in _locators:
        method_combo.addItem(loc.name)
    method_combo.setToolTip(
        "Location algorithm.  Geiger: iterative linearized least squares\n"
        "with damping that shrinks each round, arrivals weighted by 1/deltim.")
    meth_l.addWidget(method_combo)

    fix_depth_cb = QCheckBox("Fix depth")
    fix_depth_cb.setFont(QFont("Arial", 11))
    fix_depth_cb.setStyleSheet(
        f"QCheckBox {{ color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; }}"
        f"QCheckBox::indicator {{ border: 1px solid {theme.get('BORDER')}; "
        f"background: {theme.get('BG_INPUT')}; width: 13px; height: 13px; }}"
        f"QCheckBox::indicator:checked {{ background: {theme.get('ACCENT')}; }}")
    fix_depth_cb.setChecked(True)    # default for infrasound
    fix_depth_cb.setToolTip(
        "Hold depth at the initial origin's value and solve only for\n"
        "lat / lon / time.  Recommended for infrasound-constrained and\n"
        "sparse-network solutions where depth trades off with origin time.")
    meth_l.addWidget(fix_depth_cb)


    meth_l.addWidget(_lbl("Model:"))
    from ..widgets.model_combo import VelocityModelCombo
    # Shared model list (built-ins + saved local models such as PANDA, ★ for
    # the scope origin's region); this dialog remembers its own choice.
    # _scope is defined further down — resolved lazily on each refresh.
    model_combo = VelocityModelCombo(
        state_key="_loc_last_model",
        origin_fn=lambda: {'lat': _scope.get('lat'), 'lon': _scope.get('lon')})
    model_combo.setFont(mono)
    model_combo.setStyleSheet(
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")
    model_combo.setToolTip(
        "1-D velocity model used for travel times and partial derivatives\n"
        "(TauP): built-ins plus your saved local models (First Motion /\n"
        "Load model file…).  Infrasound phases use a constant celerity.")
    meth_l.addWidget(model_combo)
    meth_l.addStretch()
    outer.addWidget(meth_w)

    # ── Solver options row (norm / azimuth weight / confidence / celerity) ──
    # These are GeigerLocator options that previously had no UI, so every
    # run silently used the defaults (L2, weight 1.0, 90 %, 0.310 km/s).
    opt_w = QWidget(); opt_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    opt_l = QHBoxLayout(opt_w)
    opt_l.setContentsMargins(0, 0, 0, 0); opt_l.setSpacing(6)

    _opt_spin_ss = (
        f"QDoubleSpinBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 4px; }}")

    opt_l.addWidget(_lbl("Norm:"))
    norm_combo = QComboBox()
    norm_combo.setFont(mono)
    norm_combo.setStyleSheet(model_combo.styleSheet())
    norm_combo.addItems(["L2", "L1"])
    norm_combo.setToolTip(
        "L2: least squares (standard; one bad pick can pull the solution).\n"
        "L1: robust — picks are reweighted by 1/|residual| each round, so\n"
        "an outlier cannot hijack the location.  Use when a pick is suspect.")
    opt_l.addWidget(norm_combo)

    opt_l.addWidget(_lbl("Az weight:"))
    az_wt_sb = QDoubleSpinBox()
    az_wt_sb.setFont(mono); az_wt_sb.setStyleSheet(_opt_spin_ss)
    az_wt_sb.setRange(0.1, 10.0); az_wt_sb.setDecimals(1)
    az_wt_sb.setSingleStep(0.1); az_wt_sb.setValue(1.0)
    az_wt_sb.setToolTip(
        "Scale on each back-azimuth row's weight.  An azimuth with an\n"
        "uncertainty (delaz) is weighted statistically — its miss distance\n"
        "divided by distance × delaz, like a time residual divided by its\n"
        "deltim — so 1.0 = the statistical weight; raise or lower it to\n"
        "trust bearings more or less.  An azimuth WITHOUT delaz keeps the\n"
        "old rule: 1 km off the bearing line counts like 1 s of time error.")
    opt_l.addWidget(az_wt_sb)

    opt_l.addWidget(_lbl("Confidence:"))
    conf_combo = QComboBox()
    conf_combo.setFont(mono)
    conf_combo.setStyleSheet(model_combo.styleSheet())
    for _txt, _val in (("90%", 0.90), ("95%", 0.95), ("68%", 0.68), ("99%", 0.99)):
        conf_combo.addItem(_txt, _val)
    conf_combo.setToolTip(
        "Confidence level of the error ellipse and depth/time intervals\n"
        "written to origerr.  (The map always redraws at 95%.)")
    opt_l.addWidget(conf_combo)

    opt_l.addWidget(_lbl("Infra celerity (km/s):"))
    cel_sb = QDoubleSpinBox()
    cel_sb.setFont(mono); cel_sb.setStyleSheet(_opt_spin_ss)
    cel_sb.setRange(0.200, 0.400); cel_sb.setDecimals(3)
    cel_sb.setSingleStep(0.005); cel_sb.setValue(0.310)
    cel_sb.setToolTip(
        "Constant celerity for direct / tropospheric infrasound picks\n"
        "(I, Itr, Iw).  Winds change the effective speed; 0.310 km/s\n"
        "is the default.")
    opt_l.addWidget(cel_sb)

    opt_l.addStretch()
    outer.addWidget(opt_w)

    # ── Initial origin display ────────────────────────────────────────────────
    orig_w = QWidget(); orig_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    orig_l = QHBoxLayout(orig_w)
    orig_l.setContentsMargins(0, 0, 0, 0); orig_l.setSpacing(6)

    # ── Origin scope ──────────────────────────────────────────────────────
    # The ORID combo selects which origin this dialog relocates: its
    # hypocenter is the locate seed, its assoc arids start checked, and
    # distances/feasibility are computed from it — independent of which
    # origin is loaded in the waveform viewer.  'All' = no origin scope
    # (every arrival shown and checked, auto-seeded locate).
    _scope = {
        'orid': None,
        'arids': set(),
        'lat':  _st.state.get("event_lat"),
        'lon':  _st.state.get("event_lon"),
        'dep':  float(_st.state.get("event_depth") or 0.0),
        'time': _st.state.get("event_time"),
    }

    def _orig_text():
        if _scope['lat'] is None or _scope['lon'] is None:
            return "No origin — seed auto-derived from checked picks"
        t_str = (str(UTCDateTime(_scope['time']))[:19]
                 if _scope['time'] is not None else "?")
        tag = (f"ORID:{_scope['orid']}" if _scope['orid'] is not None
               else "viewer event")
        return (f"{tag}  {_scope['lat']:.3f}°  {_scope['lon']:.3f}°  "
                f"depth={_scope['dep']:.1f} km  {t_str}")

    orid_combo = QComboBox()
    orid_combo.setFont(mono)
    orid_combo.setStyleSheet(
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")
    orid_combo.setToolTip(
        "Origin to relocate.  Its hypocenter is the locate seed and ONLY\n"
        "its associated arrivals are shown (all checked).  To add more,\n"
        "associate picks to this origin in the waveform viewer first.\n"
        "'All' shows every arrival and auto-seeds the locate.\n"
        "Independent of the origin loaded in the viewer.")

    orig_lbl = QLabel(_orig_text())
    orig_lbl.setFont(mono)
    orig_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')};")
    orig_l.addWidget(_lbl("Origin:"))
    orig_l.addWidget(orid_combo)
    orig_l.addWidget(orig_lbl, stretch=1)
    outer.addWidget(orig_w)

    # ── Arrivals table ────────────────────────────────────────────────────────
    tbl_hdr_w = QWidget(); tbl_hdr_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    tbl_hdr_l = QHBoxLayout(tbl_hdr_w)
    tbl_hdr_l.setContentsMargins(0, 2, 0, 0); tbl_hdr_l.setSpacing(6)
    tbl_hdr_l.addWidget(_lbl("Arrivals — Time def: use the arrival time · "
                             "Az def: use the back-azimuth"))
    sel_all_btn = QPushButton("All"); sel_none_btn = QPushButton("None")
    sel_all_btn.setToolTip(
        "Tick Time def on all currently visible (filtered) arrivals.\n"
        "Hidden rows keep their check state.")
    sel_none_btn.setToolTip(
        "Untick Time def on all currently visible (filtered) arrivals.\n"
        "Hidden rows keep their check state.")
    for _sb in (sel_all_btn, sel_none_btn):
        _sb.setFont(mono)
        _sb.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:2px 8px;")
        _sb.setFixedWidth(48)
    tbl_hdr_l.addStretch()
    tbl_hdr_l.addWidget(sel_all_btn)
    tbl_hdr_l.addWidget(sel_none_btn)
    outer.addWidget(tbl_hdr_w)

    _COL_NAMES = ["Time def", "Station", "Chan", "Phase", "Dist (°)", "Time (UTC)",
                  "Uncertainty", "Residual", "Az def"]
    _AZ_COL = 8      # assoc.azdef for the scope origin — shared with the
                     # 3C Polarization Ring (db.set_azdef / get_azdef_flags)
    tbl = QTableWidget()
    tbl.setColumnCount(len(_COL_NAMES))
    tbl.setHorizontalHeaderLabels(_COL_NAMES)
    tbl.setFont(QFont("Arial", 11))
    tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_TABLE')}; "
        f"  color:{theme.get('FG_TEXT')}; border:none; "
        f"  gridline-color:{theme.get('BORDER')}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"  color:{theme.get('FG_DIM')}; "
        f"  border:none; padding:2px 4px; }}")
    tbl.verticalHeader().setVisible(False)
    tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    tbl.setSelectionBehavior(tbl.SelectionBehavior.SelectRows)
    tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)

    # Always read _st._db[0] live — never capture at build time.
    def _db():
        return _st._db[0]

    # Station coords for the distance column (traces first, then site table)
    def _station_coords():
        coords = {}
        for tr in _st.state["unique_traces"]:
            try:
                coords[tr.stats.station] = (
                    float(tr.stats.sac['stla']), float(tr.stats.sac['stlo']))
            except (AttributeError, KeyError):
                pass
        if _db() is not None:
            try:
                for site in _db().get_all_sites():
                    sta = str(site.get('sta', '')).strip()
                    if (sta and sta not in coords
                            and site.get('lat') is not None
                            and site.get('lon') is not None):
                        coords[sta] = (float(site['lat']), float(site['lon']))
            except Exception:
                pass
        return coords

    _coords = _station_coords()

    # Populate from DB.  The lists/dict/set are mutated in place (never
    # rebound) so every closure below sees a live refresh — see
    # _refresh_from_db (AutoPick / metadata edits while the dialog is open).
    _pick_rows = []  # parallel list of pick dicts
    _row_dist = []   # parallel list of delta (deg) or None
    _no_coord_stas = set()   # stations with no coordinates — unusable
    from .metadata_dialog import _NumSortItem

    def _fill_table():
        tbl.setSortingEnabled(False)
        tbl.setRowCount(0)
        _pick_rows.clear()
        _row_dist.clear()
        _no_coord_stas.clear()
        _coords.clear()
        _coords.update(_station_coords())
        if _db() is None:
            return
        picks = _db().get_all_picks()
        # Arrivals whose station has no coordinates anywhere (traces or
        # site table) can never contribute to a solution — omit them and
        # report, so the analyst can fix the site metadata.
        _usable = []
        for p in picks:
            _s = str(p.get('sta', '')).strip()
            if _s in _coords:
                _usable.append(p)
            else:
                _no_coord_stas.add(_s or '?')
        picks = _usable
        tbl.setRowCount(len(picks))
        for row_idx, p in enumerate(picks):
            _pick_rows.append(p)
            # Checkbox
            cb_item = QTableWidgetItem()
            cb_item.setFlags(cb_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            # Pick index survives header-click sorting — all later code maps
            # visual row → pick via this, never by row position.
            cb_item.setData(Qt.ItemDataRole.UserRole, row_idx)
            cb_item.setToolTip(
                "Time def: use this arrival's TIME in the location "
                "(assoc.timedef 'd').\n"
                "Unticked: the time is not used. With an origin selected it "
                "stays\nassociated as non-defining (timedef 'n'); its azimuth "
                "is still used\nif Az def is ticked. With 'All' selected, an "
                "unticked row is not used.\nSpace toggles Time def on the "
                "selected rows.")
            # Check states are set by _set_scope() once the ORID combo is
            # wired up (associated arrivals checked, everything else
            # opt-in; 'All' scope checks everything).
            cb_item.setCheckState(Qt.CheckState.Checked)
            tbl.setItem(row_idx, 0, cb_item)
            # Station
            sta = str(p.get('sta', '')).strip()
            tbl.setItem(row_idx, 1, QTableWidgetItem(sta))
            # Channel
            tbl.setItem(row_idx, 2, QTableWidgetItem(
                str(p.get('chan', '')).strip()))
            # Phase
            tbl.setItem(row_idx, 3, QTableWidgetItem(
                str(p.get('iphase', '')).strip()))
            # Distance from scope origin (deg) — filled by _set_scope()
            _row_dist.append(None)
            tbl.setItem(row_idx, 4, _NumSortItem("-"))
            # Time
            try:
                t_str = str(UTCDateTime(p.get('time', 0)))[:19]
            except Exception:
                t_str = str(p.get('time', ''))
            tbl.setItem(row_idx, 5, QTableWidgetItem(t_str))
            # Uncertainty
            deltim = p.get('deltim', -1.0)
            unc_str = f"{deltim:.3f}" if deltim > 0 else "-"
            tbl.setItem(row_idx, 6, _NumSortItem(unc_str))
            # Residual (filled after location)
            tbl.setItem(row_idx, 7, _NumSortItem("-"))
            # Az def: checkable only when the pick carries an azimuth
            az_v = _az_of(p)
            az_item = QTableWidgetItem(f"{az_v:.1f}°" if az_v >= 0 else "—")
            if az_v >= 0:
                az_item.setFlags(az_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                az_item.setCheckState(Qt.CheckState.Unchecked)
                az_item.setToolTip(
                    "Checked = this back-azimuth defines the location\n"
                    "(assoc.azdef = 'd' for the scope origin).  Shared with\n"
                    "the 3C Polarization Ring.\n"
                    "Az def checked with the row's time UNchecked = the\n"
                    "azimuth is used, the time is not (azimuth-only).")
            else:
                az_item.setFlags(az_item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                az_item.setToolTip("No azimuth measured for this arrival.")
            tbl.setItem(row_idx, _AZ_COL, az_item)
        # Header-click sorting (Station/Phase/Dist/Time/…). Enable AFTER
        # populate so setItem calls above don't reorder mid-fill.
        tbl.setSortingEnabled(True)

    _fill_table()

    def _pidx(i):
        """Pick-list index for visual row i (sort-proof)."""
        return tbl.item(i, 0).data(Qt.ItemDataRole.UserRole)

    # ── Filter row (hides rows; check states are preserved) ──────────────────
    filt_w = QWidget(); filt_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    filt_l = QHBoxLayout(filt_w)
    filt_l.setContentsMargins(0, 2, 0, 0); filt_l.setSpacing(6)
    filt_l.addWidget(_lbl("Filter:"))

    _combo_ss = (
        f"QComboBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 6px; }}"
        f"QComboBox QAbstractItemView {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"selection-background-color:{theme.get('ACCENT')}; }}")

    sta_filter = QComboBox(); sta_filter.setFont(mono)
    sta_filter.setStyleSheet(_combo_ss)
    sta_filter.addItem("All stations")
    sta_filter.addItems(sorted({str(p.get('sta', '')).strip()
                                for p in _pick_rows} - {''}))
    sta_filter.setToolTip("Show only arrivals from this station.")
    filt_l.addWidget(sta_filter)

    pha_filter = QComboBox(); pha_filter.setFont(mono)
    pha_filter.setStyleSheet(_combo_ss)
    pha_filter.addItem("All phases")
    pha_filter.addItems(sorted({str(p.get('iphase', '')).strip()
                                for p in _pick_rows} - {''}))
    pha_filter.setToolTip("Show only arrivals with this phase label.")
    filt_l.addWidget(pha_filter)

    _spin_ss = (
        f"QDoubleSpinBox {{ background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:2px 4px; }}")
    filt_l.addWidget(_lbl("Dist (°):"))
    dmin_sb = QDoubleSpinBox(); dmax_sb = QDoubleSpinBox()
    for _sp, _v in ((dmin_sb, 0.0), (dmax_sb, 180.0)):
        _sp.setFont(mono); _sp.setStyleSheet(_spin_ss)
        _sp.setRange(0.0, 180.0); _sp.setDecimals(1)
        _sp.setSingleStep(1.0); _sp.setValue(_v)
        _sp.setToolTip(
            "Distance limits (degrees from the initial origin).\n"
            "Arrivals with unknown distance are always shown.")
    filt_l.addWidget(dmin_sb)
    filt_l.addWidget(_lbl("to"))
    filt_l.addWidget(dmax_sb)

    filt_l.addStretch()
    outer.addWidget(filt_w)

    def _apply_filter():
        sta_sel = sta_filter.currentText()
        pha_sel = pha_filter.currentText()
        dmin, dmax = dmin_sb.value(), dmax_sb.value()
        n_vis = 0
        for i in range(tbl.rowCount()):
            k = _pidx(i)
            p = _pick_rows[k]
            vis = True
            if sta_sel != "All stations" \
                    and str(p.get('sta', '')).strip() != sta_sel:
                vis = False
            if vis and pha_sel != "All phases" \
                    and str(p.get('iphase', '')).strip() != pha_sel:
                vis = False
            if vis and _scope['orid'] is not None:
                # ORID scope: show ONLY this origin's associated arrivals.
                # Add more by associating picks in the waveform viewer.
                _arid = p.get('arid')
                if _arid is None or int(_arid) not in _scope['arids']:
                    vis = False
            if vis and _row_dist[k] is not None \
                    and not (dmin <= _row_dist[k] <= dmax):
                vis = False
            tbl.setRowHidden(i, not vis)
            n_vis += vis
        return n_vis

    sta_filter.currentTextChanged.connect(lambda *_: _apply_filter())
    pha_filter.currentTextChanged.connect(lambda *_: _apply_filter())
    dmin_sb.valueChanged.connect(lambda *_: _apply_filter())
    dmax_sb.valueChanged.connect(lambda *_: _apply_filter())

    # All / None operate on visible (filtered) rows only, so successive
    # filter → All/None passes accumulate without disturbing prior choices.
    def _set_all_checks(state_val):
        for i in range(tbl.rowCount()):
            if not tbl.isRowHidden(i):
                tbl.item(i, 0).setCheckState(state_val)

    # Spacebar toggles the Time def checkbox of the selected row(s) — so the
    # analyst can arrow up/down the phase list and hit space to
    # include/exclude picks without the mouse.
    _tbl_key_orig = tbl.keyPressEvent

    def _tbl_key(ev):
        if ev.key() == Qt.Key.Key_Space:
            rows = sorted({ix.row() for ix in tbl.selectedIndexes()})
            if not rows and tbl.currentRow() >= 0:
                rows = [tbl.currentRow()]
            for r in rows:
                it = tbl.item(r, 0)
                if it is not None:
                    it.setCheckState(
                        Qt.CheckState.Unchecked
                        if it.checkState() == Qt.CheckState.Checked
                        else Qt.CheckState.Checked)
            ev.accept()
            return
        _tbl_key_orig(ev)

    tbl.keyPressEvent = _tbl_key

    sel_all_btn.clicked.connect(lambda: _set_all_checks(Qt.CheckState.Checked))
    sel_none_btn.clicked.connect(lambda: _set_all_checks(Qt.CheckState.Unchecked))
    outer.addWidget(tbl, stretch=1)

    # ── Locate / status row ───────────────────────────────────────────────────
    loc_w = QWidget(); loc_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    loc_l = QHBoxLayout(loc_w)
    loc_l.setContentsMargins(0, 2, 0, 0); loc_l.setSpacing(6)

    locate_btn = QPushButton("Locate")
    locate_btn.setToolTip(
        "Run the locator on the Time def times and Az def azimuths, starting from the initial\n"
        "origin.  Nothing is written to the database until Accept.")
    locate_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    locate_btn.setStyleSheet(
        f"background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; "
        f"border:none; padding:4px 14px;")
    loc_l.addWidget(locate_btn)

    stat_lbl = QLabel("")
    stat_lbl.setFont(mono)
    stat_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')};")
    stat_lbl.setWordWrap(True)
    if _no_coord_stas:
        _omit = sorted(_no_coord_stas)
        _shown = ", ".join(_omit[:8]) + (
            f", … +{len(_omit)-8} more" if len(_omit) > 8 else "")
        stat_lbl.setText(
            f"{len(_omit)} station(s) omitted — no coordinates in site "
            f"table: {_shown}")

        fetch_btn = QPushButton("Fetch coords")
        fetch_btn.setFont(mono)
        fetch_btn.setStyleSheet(
            f"background:{theme.get('BG_INPUT')}; "
            f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
            f"border:none; padding:3px 10px;")
        fetch_btn.setToolTip(
            "Query the IRIS FDSN station service for the omitted stations\n"
            "and add site rows, then reopen this dialog with them included.")

        def _fetch_coords():
            fetch_btn.setEnabled(False)
            stat_lbl.setText("Fetching station coordinates from IRIS…")
            QApplication.processEvents()
            _ep = None
            try:
                _t = _st.state.get("event_time")
                if _t is not None:
                    _ep = float(UTCDateTime(_t))
            except Exception:
                _ep = None
            try:
                from ..analysis.metadata import fetch_missing_sites
                n = fetch_missing_sites(
                    _db(), [('', s) for s in _no_coord_stas], epoch=_ep)
            except Exception as e:
                stat_lbl.setText(f"Site fetch failed: {e}")
                fetch_btn.setEnabled(True)
                return
            if n:
                dlg.close()
                location_dialog()   # rebuild with the new site rows
            else:
                stat_lbl.setText(
                    "No coordinates found at IRIS for the omitted "
                    "station(s).")
                fetch_btn.setEnabled(True)

        fetch_btn.clicked.connect(_fetch_coords)
        loc_l.addWidget(fetch_btn)
    loc_l.addWidget(stat_lbl, stretch=1)
    outer.addWidget(loc_w)

    # ── Results display ───────────────────────────────────────────────────────
    res_lbl = QLabel("")
    res_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')}; "
        f"padding:2px 0px;")
    res_lbl.setWordWrap(True)
    outer.addWidget(res_lbl)

    # ── Accept / Reject / Close ───────────────────────────────────────────────
    bot_w = QWidget(); bot_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    bot_l = QHBoxLayout(bot_w)
    bot_l.setContentsMargins(0, 2, 0, 0); bot_l.setSpacing(6)

    accept_btn = QPushButton("Accept")
    accept_btn.setToolTip(
        "Save the solution as a new origin (with origerr uncertainty and\n"
        "assoc residuals) and make it the active origin.")
    accept_btn.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    accept_btn.setStyleSheet(
        f"background:{theme.get('SUCCESS')}; "
        f"color:{theme.fg_for(theme.get('SUCCESS'))}; "
        f"border:none; padding:4px 14px;")
    accept_btn.setEnabled(False)
    bot_l.addWidget(accept_btn)

    # Update-in-place: overwrite the scope origin instead of inserting a
    # new one.  Its assoc rows are replaced by the checked picks.  Label
    # and visibility follow the ORID combo (hidden for 'All').
    update_cb = QCheckBox("Update in place")
    update_cb.setFont(QFont("Arial", 11))
    update_cb.setStyleSheet(
        f"QCheckBox {{ color:{theme.get('FG_TEXT')}; "
        f"background:{theme.get('BG_PANEL')}; }}"
        f"QCheckBox::indicator {{ border: 1px solid {theme.get('BORDER')}; "
        f"background: {theme.get('BG_INPUT')}; width: 13px; height: 13px; }}"
        f"QCheckBox::indicator:checked {{ background: {theme.get('ACCENT')}; }}")
    bot_l.addWidget(update_cb)

    reject_btn = QPushButton("Reject")
    reject_btn.setToolTip("Discard the solution — nothing is saved.")
    reject_btn.setFont(QFont("Arial", 12))
    reject_btn.setStyleSheet(
        f"background:{theme.get('DANGER')}; "
        f"color:{theme.fg_for(theme.get('DANGER'))}; "
        f"border:none; padding:4px 14px;")
    reject_btn.setEnabled(False)
    bot_l.addWidget(reject_btn)

    show_map_btn = QPushButton("Show on Map")
    show_map_btn.setToolTip(
        "Preview the solution on the station map with its 95% confidence\n"
        "ellipse (no database write).")
    show_map_btn.setFont(QFont("Arial", 12))
    show_map_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:4px 14px;")
    show_map_btn.setEnabled(False)

    def _show_on_map():
        result = _last_result[0]
        if result is None:
            return
        try:
            from .map_dialog import map_dialog, add_preview_marker, remove_preview_marker
            from PySide6.QtCore import QTimer
            map_dialog()
            if _preview_marker[0] is not None:
                remove_preview_marker(_preview_marker[0])
            _preview_marker[0] = add_preview_marker(
                result.lat, result.lon, result=result)
            mpw = _st._map_pw_ref[0]
            if mpw is not None:
                half = 1.2
                _lat, _lon = result.lat, result.lon
                def _do_zoom():
                    try:
                        mpw.setXRange(_lon - half, _lon + half, padding=0)
                        mpw.setYRange(_lat - half, _lat + half, padding=0)
                    except Exception:
                        pass
                QTimer.singleShot(150, _do_zoom)
        except Exception as e:
            print(f"  show on map: {e}")

    show_map_btn.clicked.connect(_show_on_map)
    bot_l.addWidget(show_map_btn)

    bot_l.addStretch()

    close_btn = QPushButton("Close")
    close_btn.setFont(mono)
    close_btn.setStyleSheet(
        f"background:{theme.get('BG_INPUT')}; "
        f"color:{theme.fg_for(theme.get('BG_INPUT'))}; "
        f"border:none; padding:4px 14px;")
    close_btn.clicked.connect(dlg.accept)
    bot_l.addWidget(close_btn)
    outer.addWidget(bot_w)

    # ── State for preview ─────────────────────────────────────────────────────
    _last_result = [None]   # LocationResult
    _last_stations = [{}]   # station coords dict from last Locate run
    _preview_marker = [None]  # map marker item
    _dedupe_note = [""]       # co-located sensors collapsed in the last run

    # ── Locate callback ───────────────────────────────────────────────────────
    def _locate():
        # Gather checked picks
        # A row goes to the locator when its TIME is checked (column 0) or
        # its AZIMUTH is defining — Az def checked with the time unchecked
        # is an azimuth-only pick (e.g. an unreviewed AutoPick associated
        # with timedef 'n'): its bearing is used, its time is not.
        checked_picks = []
        for i in range(tbl.rowCount()):
            t_on = tbl.item(i, 0).checkState() == Qt.CheckState.Checked
            az_on = _az_defining(i)
            if not (t_on or az_on):
                continue
            p = _pick_rows[_pidx(i)]
            checked_picks.append({
                'arid':        p.get('arid'),
                'sta':         str(p.get('sta', '')).strip(),
                'chan':         str(p.get('chan', '')).strip(),
                'time':        float(p.get('time', 0)),
                'phase':       str(p.get('iphase', '')).strip(),
                'uncertainty': float(p.get('deltim', -1.0)),
                'time_defining': t_on,
                # azimuth row ONLY when marked defining (assoc.azdef 'd')
                'azimuth':     _az_of(p) if az_on else -1.0,
                'delaz':       _delaz_of(p) if az_on else -1.0,
                'slow':        float(p.get('slow', -1.0)),
                '_snr':        float(p.get('snr', -1.0) or -1.0),
            })

        # Co-located sensors (IU.COLA.00 / .10 — arrival chan BHZ00 /
        # BHZ10): one station, one vote.  Per station + phase, keep the
        # location whose best pick has the highest SNR; drop the others.
        from ..datasources.wfdisc_source import split_chan_loc
        # Time picks and azimuth-only picks compete separately, so an
        # azimuth-only pick on .10 never displaces the time pick on .00.
        _groups = {}
        for cp in checked_picks:
            _groups.setdefault((cp['sta'], cp['phase'], cp['time_defining']),
                               []).append(cp)
        _drop, _notes = set(), []
        for (sta_, ph_, _td), grp in _groups.items():
            by_loc = {}
            for cp in grp:
                by_loc.setdefault(split_chan_loc(cp['chan'])[1], []).append(cp)
            if len(by_loc) < 2:
                continue
            best_loc = max(by_loc, key=lambda l: max(c['_snr'] for c in by_loc[l]))
            keep = by_loc[best_loc]
            for l, cps in by_loc.items():
                if l != best_loc:
                    _drop |= {id(c) for c in cps}
            _notes.append(f"{sta_} {ph_}: {keep[0]['chan']} "
                          f"(SNR {max(c['_snr'] for c in keep):.1f}) over "
                          + ", ".join(cps[0]['chan'] for l, cps in by_loc.items()
                                      if l != best_loc))
        if _drop:
            checked_picks = [cp for cp in checked_picks if id(cp) not in _drop]
            print(f"  [LOCATE] co-located sensors: {'; '.join(_notes)}")
        _dedupe_note[0] = ("One pick per station — " + "; ".join(_notes)
                           if _notes else "")

        time_picks = [cp for cp in checked_picks if cp['time_defining']]
        if len(checked_picks) < 3:
            stat_lbl.setText("Need at least 3 arrivals (times or defining "
                             "azimuths).")
            return
        if not time_picks:
            stat_lbl.setText("Need at least one arrival TIME — azimuths alone "
                             "cannot fix the origin time.")
            return

        # Initial origin from state
        # Gather station coordinates
        stations = {}
        for tr in _st.state["unique_traces"]:
            try:
                stations[tr.stats.station] = {
                    'lat': float(tr.stats.sac['stla']),
                    'lon': float(tr.stats.sac['stlo']),
                    'elev': float(tr.stats.sac.get('stel', 0.0)),
                }
            except (AttributeError, KeyError):
                pass
        if _db() is not None:
            try:
                for site in _db().get_all_sites():
                    sta = str(site.get('sta', '')).strip()
                    if sta and sta not in stations:
                        slat = site.get('lat')
                        slon = site.get('lon')
                        if slat is not None and slon is not None:
                            stations[sta] = {
                                'lat': float(slat), 'lon': float(slon),
                                'elev': float(site.get('elev', 0.0)),
                            }
            except Exception:
                pass
        _last_stations[0] = stations

        # ── Seed from the scope origin; auto-seed if none is set ──────────
        lat = _scope['lat']
        lon = _scope['lon']
        t   = _scope['time']
        dep = _scope['dep']

        if lat is None or lon is None or t is None:
            # Tier 1: FK back-azimuth intersection from 2+ arrays
            initial = _auto_seed_from_fk(checked_picks, stations, _db())
            # Tier 2: earliest-arrival station (time picks only — an
            # azimuth-only pick's time is not trusted)
            if initial is None:
                initial = _auto_seed_from_earliest(time_picks, stations)
            if initial is None:
                stat_lbl.setText("Cannot seed location — no station coords for checked picks.")
                return
            stat_lbl.setText(f"Auto-seeded from {initial.get('_source', 'picks')}")
        else:
            initial = {
                'lat': float(lat), 'lon': float(lon),
                'depth': float(dep), 'time': float(t),
            }

        # Get locator
        loc_name = method_combo.currentText()
        from ..location import get_locator
        locator = get_locator(loc_name)
        if locator is None:
            stat_lbl.setText(f"Locator '{loc_name}' not found.")
            return

        options = {
            'fix_depth': fix_depth_cb.isChecked(),
            'depth_km': float(initial.get('depth', 0.0)),
            'model': model_combo.model(),
            'use_azimuth': any(float(cp.get('azimuth', -1.0)) >= 0
                               for cp in checked_picks),
            'norm': norm_combo.currentText(),
            'azimuth_weight': float(az_wt_sb.value()),
            'confidence': float(conf_combo.currentData()),
            'infra_celerity': float(cel_sb.value()),
        }

        stat_lbl.setText(f"Locating with {loc_name}…")
        locate_btn.setEnabled(False)

        def _worker():
            s = _sigs_ref()
            try:
                result = locator.locate(checked_picks, stations,
                                        initial, options)
                if s:
                    s.location_done.emit(result)
            except Exception as exc:
                if s:
                    s.location_done.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_location_done(payload):
        locate_btn.setEnabled(True)
        if payload is None:
            stat_lbl.setText("Location failed — insufficient data or diverged.")
            return
        if isinstance(payload, str):
            stat_lbl.setText(f"Error: {payload}")
            return

        result = payload
        _last_result[0] = result

        conv = "converged" if result.converged else "NOT converged"
        stat_lbl.setText(
            f"{result.algorithm}: {result.iterations} iterations, {conv}, "
            f"RMS = {result.rms:.3f} s")

        # Format result
        try:
            t_str = str(UTCDateTime(result.time))[:19]
        except Exception:
            t_str = f"{result.time:.1f}"
        from ..analysis.feregion import region_label
        _reg = region_label(result.lat, result.lon)
        lines = [
            f"Lat: {result.lat:.4f}°  Lon: {result.lon:.4f}°  "
            f"Depth: {result.depth:.1f} km  Time: {t_str}"
            + (f"  ·  {_reg}" if _reg else ""),
        ]
        if result.smajax > 0:
            lines.append(
                f"Error ellipse ({getattr(result, 'conf', 0.90) * 100:.0f}%): "
                f"{result.smajax:.1f} × {result.sminax:.1f} km  "
                f"strike {result.strike:.0f}°")
        if result.stime > 0:
            lines.append(f"Time uncertainty: {result.stime:.2f} s")
        if getattr(result, "note", ""):
            lines.append(f"⚠ {result.note}")
        if _dedupe_note[0]:
            lines.append(_dedupe_note[0])
        res_lbl.setText("\n".join(lines))

        # Update residual column (sorting paused — setText on the sorted
        # column would reorder rows mid-loop)
        tbl.setSortingEnabled(False)
        for i in range(tbl.rowCount()):
            p = _pick_rows[_pidx(i)]
            arid = p.get('arid')
            if arid in result.residuals:
                tres = result.residuals[arid]
                # azimuth-only pick: its time was not fitted — shown in
                # parentheses so it isn't read as a fit residual
                used = tbl.item(i, 0).checkState() == Qt.CheckState.Checked
                tbl.item(i, 7).setText(f"{tres:+.3f}" if used
                                       else f"({tres:+.3f})")
            else:
                tbl.item(i, 7).setText("-")
        tbl.setSortingEnabled(True)

        accept_btn.setEnabled(True)
        reject_btn.setEnabled(True)
        show_map_btn.setEnabled(True)

    s = _sigs_ref()
    if s:
        connect_until_closed(dlg, s.location_done, _on_location_done)

    locate_btn.clicked.connect(_locate)

    # ── Accept callback ───────────────────────────────────────────────────────
    def _accept():
        result = _last_result[0]
        if result is None:
            return

        orid = _scope['orid']
        stations = _last_stations[0]

        _d = _db()
        if _d is not None:
            _in_place = (update_cb.isChecked()
                         and _scope['orid'] is not None)
            _old_assoc = {}
            if _in_place:
                # Overwrite the scope origin.  Its assoc rows are rewritten
                # below: rows the solution used as they were used, every
                # OTHER old association kept as non-defining (timedef 'n',
                # azdef 'd' → 'n') — unticking a row makes it non-defining,
                # it never silently un-associates an arrival (e.g. an
                # AutoPick associated for its azimuth, or a 'measured, not
                # defining' decision).
                orid = int(_scope['orid'])
                try:
                    _old_assoc = {int(a['arid']): a
                                  for a in _d.get_assocs_for_orid(orid)
                                  if a.get('arid') is not None}
                except Exception as e:
                    print(f"  assoc snapshot orid={orid}: {e}")
                _d.update_origin(
                    orid, lat=result.lat, lon=result.lon,
                    depth=result.depth, time=result.time,
                    auth='GWV', algorithm=result.algorithm,
                    nass=result.nass, ndef=result.ndef)
                try:
                    _d.delete_associations(orid)
                except Exception as e:
                    print(f"  delete_associations orid={orid}: {e}")
            else:
                # Insert — add_origin returns existing orid on exact duplicate
                orid = _d.add_origin(
                    lat=result.lat, lon=result.lon,
                    depth=result.depth, time_epoch=result.time,
                    auth='GWV',
                    algorithm=result.algorithm,
                    nass=result.nass,
                    ndef=result.ndef,
                )

            # (nass / ndef are set once the associations are written below)
            try:
                _d.write_origerr(orid, result)
            except Exception as e:
                print(f"  write_origerr: {e}")

            # Write assoc rows for every pick the solution used: time
            # checked, or azimuth defining.  An azimuth-only pick keeps
            # timedef 'n'.  On Update in place, old associations of rows
            # NOT used are rewritten as non-defining (see above).
            from obspy.geodetics.base import gps2dist_azimuth as _g2d
            n_assoc = 0
            _written = set()
            for i in range(tbl.rowCount()):
                t_on = tbl.item(i, 0).checkState() == Qt.CheckState.Checked
                az_on = _az_defining(i)
                p = _pick_rows[_pidx(i)]
                arid = p.get('arid')
                if arid is None:
                    continue
                kept = None
                if not (t_on or az_on):
                    kept = _old_assoc.get(int(arid))
                    if kept is None:
                        continue          # not used, not associated before
                sta = str(p.get('sta', '')).strip()
                phase = str(p.get('iphase', '')).strip()
                tres = result.residuals.get(arid, -999.0)
                _az_obs = _az_of(p)
                if kept is not None:
                    # non-defining now; a recorded azimuth decision survives
                    _old_az = (kept.get('azdef') or '-')
                    _azdef = 'n' if _old_az == 'd' else _old_az
                    phase = str(kept.get('phase') or phase).strip()
                else:
                    _azdef = ('d' if az_on else
                              'n' if _az_obs >= 0 else '-')
                _azres = -999.0
                _delta = _seaz = _esaz = -1.0
                try:
                    if sta in stations:
                        _dd, _az, _baz = _g2d(
                            result.lat, result.lon,
                            stations[sta]['lat'], stations[sta]['lon'])
                        _delta = _dd / 1000.0 / 111.195
                        _seaz  = _baz
                        _esaz  = _az
                        if _az_obs >= 0:
                            _azres = ((_az_obs - _baz + 180.0) % 360.0) - 180.0
                except Exception:
                    pass
                try:
                    _d.associate(
                        arid=arid, orid=orid, phase=phase,
                        sta=sta, delta=_delta, seaz=_seaz, esaz=_esaz,
                        timeres=tres, azres=_azres, azdef=_azdef,
                        timedef=None if t_on else 'n')
                    n_assoc += 1
                    _written.add(int(arid))
                except Exception as e:
                    print(f"  associate arid={arid}: {e}")
            # Old associations of arrivals not in the table at all (e.g. a
            # station with no coordinates) are put back unchanged but
            # non-defining — never dropped by an in-place Accept.
            for arid, a in _old_assoc.items():
                if arid in _written:
                    continue
                try:
                    _old_az = (a.get('azdef') or '-')
                    # every stored value carried over (0.0 is a value —
                    # never `or -1`); only the defining flags change
                    _d.associate(
                        arid=arid, orid=orid,
                        phase=str(a.get('phase') or '-'),
                        sta=str(a.get('sta') or ''),
                        delta=_num(a.get('delta'), -1.0),
                        seaz=_num(a.get('seaz'), -1.0),
                        esaz=_num(a.get('esaz'), -1.0),
                        timeres=_num(a.get('timeres'), -999.0),
                        azres=_num(a.get('azres'), -999.0),
                        slores=_num(a.get('slores'), -999.0),
                        wgt=_num(a.get('wgt'), -1.0),
                        azdef='n' if _old_az == 'd' else _old_az,
                        timedef='n')
                    n_assoc += 1
                except Exception as e:
                    print(f"  re-associate arid={arid}: {e}")
            # origin.nass = every associated arrival (defining or not);
            # ndef = time-defining ones (from the solution)
            try:
                _d.update_origin_stats(orid, n_assoc, result.ndef,
                                       result.algorithm)
            except Exception as e:
                print(f"  update_origin_stats: {e}")
            print(f"  Location accepted: orid={orid}, {n_assoc} assoc rows "
                  f"written{' (updated in place)' if _in_place else ''}")
            # Assoc rows changed — drop the cached arid→orid map so pick
            # label colors reflect the new associations.
            try:
                from .. import picks as _pk
                _pk.invalidate_assoc_map()
            except Exception:
                pass

        # Update state
        from ..actions import set_event
        set_event(
            lat=result.lat, lon=result.lon,
            time=result.time,
            label=_st.state.get("event_label", ""),
            depth=result.depth,
            orid=orid,
        )

        # Clear preview marker
        try:
            from .map_dialog import remove_preview_marker
            if _preview_marker[0] is not None:
                remove_preview_marker(_preview_marker[0])
                _preview_marker[0] = None
        except Exception:
            pass

        # Explicitly update map (+ its solutions table — the accepted
        # origin is now a DB row)
        try:
            from .map_dialog import update_map, _refresh_solutions_table
            update_map()
            _refresh_solutions_table()
        except Exception:
            pass

        if update_cb.isChecked() and _scope['orid'] is not None:
            stat_lbl.setText(f"Location accepted — ORID:{orid} updated "
                             "in place.")
        else:
            stat_lbl.setText(f"Location accepted — saved as ORID:{orid}.")
        accept_btn.setEnabled(False)
        reject_btn.setEnabled(False)
        show_map_btn.setEnabled(False)

        # Refresh the metadata editor's origin tables if it is open
        try:
            from .metadata_dialog import refresh_meta_tabs
            refresh_meta_tabs({'Origin', 'Origerr', 'Assoc'})
        except Exception as e:
            print(f"  location accept: metadata refresh: {e}")

        # Rebuild the ORID combo (a new origin may exist) and select the
        # accepted origin so a follow-up Locate iterates on it; keep the
        # current check states — they ARE its assoc rows now.
        _rebuild_combo(select_orid=orid)
        _set_scope(orid, reset_checks=False)

        # Refresh event bar
        bar = _st._event_bar[0]
        if bar is not None:
            bar.refresh()

    accept_btn.clicked.connect(_accept)

    # ── Reject callback ───────────────────────────────────────────────────────
    def _reject():
        _last_result[0] = None
        res_lbl.setText("")
        stat_lbl.setText("Location rejected.")
        accept_btn.setEnabled(False)
        reject_btn.setEnabled(False)
        show_map_btn.setEnabled(False)
        # Reset residual column (pause sorting — see _on_location_done)
        tbl.setSortingEnabled(False)
        for i in range(tbl.rowCount()):
            tbl.item(i, 7).setText("-")
        tbl.setSortingEnabled(True)
        # Remove preview marker
        try:
            from .map_dialog import remove_preview_marker
            if _preview_marker[0] is not None:
                remove_preview_marker(_preview_marker[0])
                _preview_marker[0] = None
        except Exception:
            pass

    reject_btn.clicked.connect(_reject)

    # ── Origin-scope machinery (needs update_cb + _apply_filter built) ────────
    _loading_az = [False]

    def _az_toggled(item):
        """Az def clicked: write assoc.azdef for the scope origin now, so
        the 3C Polarization Ring and this dialog always agree.  With no
        origin in scope (All) the choice is kept and written on Accept."""
        if _loading_az[0] or item.column() != _AZ_COL:
            return
        if not item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return
        orid = _scope.get('orid')
        p = _pick_rows[_pidx(item.row())]
        arid = p.get('arid')
        if orid is None or arid is None or _db() is None:
            return
        try:
            _db().set_azdef(int(arid), int(orid),
                            item.checkState() == Qt.CheckState.Checked)
        except Exception as e:
            print(f"  location dialog: set_azdef arid={arid}: {e}")
    tbl.itemChanged.connect(_az_toggled)

    def _az_defining(i):
        """True if visual row i's azimuth is checked as defining."""
        it = tbl.item(i, _AZ_COL)
        return (it is not None and bool(it.flags() & Qt.ItemFlag.ItemIsUserCheckable)
                and it.checkState() == Qt.CheckState.Checked)

    def _set_scope(orid, reset_checks=True):
        """Point the dialog at origin *orid* (None = All): load its
        hypocenter as the seed, recompute distances/feasibility, and
        (optionally) reset check states to its associated arrivals."""
        _scope['orid'] = orid
        _scope['arids'] = set()
        _scope['time_off'] = set()     # associated with timedef 'n'
        _azdef = {}
        if orid is not None and _db() is not None:
            try:
                _azdef = _db().get_azdef_flags(int(orid))
            except Exception as e:
                print(f"  location dialog: azdef lookup failed: {e}")
        if orid is None:
            _scope.update(
                lat=_st.state.get("event_lat"),
                lon=_st.state.get("event_lon"),
                dep=float(_st.state.get("event_depth") or 0.0),
                time=_st.state.get("event_time"))
        else:
            o = None
            try:
                o = _db().get_origin(int(orid)) if _db() is not None else None
            except Exception as e:
                print(f"  location dialog: origin {orid} lookup: {e}")
            if o is not None:
                _scope.update(
                    lat=float(o['lat']), lon=float(o['lon']),
                    dep=float(o.get('depth') or 0.0),
                    time=float(o['time']))
            try:
                for a in _db().get_all_assoc():
                    if int(a.get('orid', -1)) == int(orid):
                        _scope['arids'].add(int(a.get('arid', -1)))
                        # timedef 'n': associated for its azimuth only (e.g.
                        # an unreviewed AutoPick) — its time starts unchecked
                        if (a.get('timedef') or '-') == 'n':
                            _scope['time_off'].add(int(a.get('arid', -1)))
            except Exception as e:
                print(f"  location dialog: assoc lookup failed: {e}")

        from obspy.geodetics import locations2degrees
        tbl.setSortingEnabled(False)
        for i in range(tbl.rowCount()):
            k = _pidx(i)
            p = _pick_rows[k]
            sta = str(p.get('sta', '')).strip()
            dist = None
            if (_scope['lat'] is not None and _scope['lon'] is not None
                    and sta in _coords):
                try:
                    dist = float(locations2degrees(
                        _scope['lat'], _scope['lon'], *_coords[sta]))
                except Exception:
                    dist = None
            _row_dist[k] = dist
            tbl.item(i, 4).setText(f"{dist:.2f}" if dist is not None else "-")
            if reset_checks:
                if orid is None:
                    st_val = Qt.CheckState.Checked
                else:
                    _arid = p.get('arid')
                    st_val = (Qt.CheckState.Checked
                              if _arid is not None
                              and int(_arid) in _scope['arids']
                              and int(_arid) not in _scope['time_off']
                              else Qt.CheckState.Unchecked)
                tbl.item(i, 0).setCheckState(st_val)
            # Az def from assoc.azdef for this origin ('d' only)
            az_it = tbl.item(i, _AZ_COL)
            if az_it is not None and az_it.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                _arid = p.get('arid')
                _loading_az[0] = True
                az_it.setCheckState(
                    Qt.CheckState.Checked
                    if _arid is not None and _azdef.get(int(_arid)) == 'd'
                    else Qt.CheckState.Unchecked)
                _loading_az[0] = False
        tbl.setSortingEnabled(True)

        orig_lbl.setText(_orig_text())
        update_cb.setVisible(orid is not None)
        if orid is not None:
            update_cb.setText(f"Update ORID:{orid} in place")
            update_cb.setToolTip(
                f"Accept overwrites ORID:{orid} (hypocenter and origerr)\n"
                "instead of inserting a new origin.  Its associations are\n"
                "rewritten from the checked picks; arrivals it already had\n"
                "that you left unchecked STAY associated, as non-defining\n"
                "(timedef 'n', azdef 'n') — nothing is un-associated.")
        else:
            update_cb.setChecked(False)
        _apply_filter()

    _known_orids = [set()]   # orids in the combo — live refresh spots new ones

    def _rebuild_combo(select_orid=None):
        """(Re)populate the ORID combo without firing _set_scope."""
        orid_combo.blockSignals(True)
        orid_combo.clear()
        orid_combo.addItem("All", None)
        sel_idx = 0
        if _db() is not None:
            try:
                for o in sorted(_db().get_origins(),
                                key=lambda o: int(o.get('orid', -1))):
                    _oid = int(o['orid'])
                    try:
                        _t = str(UTCDateTime(float(o['time'])))[11:19]
                    except Exception:
                        _t = "?"
                    orid_combo.addItem(
                        f"ORID:{_oid}  {float(o['lat']):.2f} "
                        f"{float(o['lon']):.2f}  {_t}", _oid)
                    if select_orid is not None and _oid == int(select_orid):
                        sel_idx = orid_combo.count() - 1
            except Exception as e:
                print(f"  location dialog: origin list failed: {e}")
        orid_combo.setCurrentIndex(sel_idx)
        orid_combo.blockSignals(False)
        _known_orids[0] = {orid_combo.itemData(i)
                           for i in range(orid_combo.count())} - {None}

    orid_combo.currentIndexChanged.connect(
        lambda idx: _set_scope(orid_combo.itemData(idx)))

    # Open scoped to the viewer's active origin (if any), else All.
    _init_orid = _st.state.get("orid")
    _rebuild_combo(select_orid=_init_orid)
    _set_scope(orid_combo.currentData())

    # ── Live refresh: picks/origins changed elsewhere (AutoPick, picking in
    # the viewer, metadata edits) while this dialog is open ────────────────
    def _refresh_from_db():
        try:
            prev_orid = _scope.get('orid')
            # Snapshot the analyst's in-progress check states + residuals by
            # arid so a refresh never clobbers edits on existing rows.
            snap = {}
            for i in range(tbl.rowCount()):
                _a = _pick_rows[_pidx(i)].get('arid')
                if _a is None:
                    continue
                az_it = tbl.item(i, _AZ_COL)
                snap[int(_a)] = (
                    tbl.item(i, 0).checkState(),
                    az_it.checkState() if az_it is not None else None,
                    tbl.item(i, 7).text())
            sta_sel = sta_filter.currentText()
            pha_sel = pha_filter.currentText()

            # Follow the viewer's active origin when it is NEW (e.g. AutoPick
            # just created it); otherwise keep the analyst's selection.
            now = set()
            if _db() is not None:
                try:
                    now = {int(o['orid']) for o in _db().get_origins()}
                except Exception as e:
                    print(f"  location dialog: refresh origin list: {e}")
            act = _st.state.get("orid")
            new_orids = now - _known_orids[0]
            if act is not None and int(act) in new_orids:
                target = int(act)
            elif prev_orid is not None and int(prev_orid) in now:
                target = prev_orid
            else:
                target = act if (act is not None and int(act) in now) else None

            tbl.blockSignals(True)
            try:
                _fill_table()
            finally:
                tbl.blockSignals(False)

            for cb, sel, allt, key in (
                    (sta_filter, sta_sel, "All stations", 'sta'),
                    (pha_filter, pha_sel, "All phases", 'iphase')):
                cb.blockSignals(True)
                cb.clear()
                cb.addItem(allt)
                cb.addItems(sorted({str(p.get(key, '')).strip()
                                    for p in _pick_rows} - {''}))
                _ix = cb.findText(sel)
                cb.setCurrentIndex(_ix if _ix >= 0 else 0)
                cb.blockSignals(False)

            _rebuild_combo(select_orid=target)
            _set_scope(orid_combo.currentData())

            # Same scope → restore the snapshot on rows that still exist;
            # new rows keep the defaults _set_scope just gave them.
            if orid_combo.currentData() == prev_orid and snap:
                tbl.setSortingEnabled(False)
                _loading_az[0] = True
                try:
                    for i in range(tbl.rowCount()):
                        _a = _pick_rows[_pidx(i)].get('arid')
                        if _a is None or int(_a) not in snap:
                            continue
                        t_st, az_st, res = snap[int(_a)]
                        tbl.item(i, 0).setCheckState(t_st)
                        az_it = tbl.item(i, _AZ_COL)
                        if (az_st is not None and az_it is not None
                                and az_it.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                            az_it.setCheckState(az_st)
                        tbl.item(i, 7).setText(res)
                finally:
                    _loading_az[0] = False
                    tbl.setSortingEnabled(True)
            print(f"  location dialog: live refresh — {len(_pick_rows)} "
                  f"arrivals, scope ORID:{orid_combo.currentData()}")
        except RuntimeError:
            pass   # dialog widgets already deleted
        except Exception as e:
            print(f"  location dialog: live refresh failed: {e}")

    # AutoPick emits origin_changed (set_event) and arrivals_changed back to
    # back — coalesce into one refresh.
    _refresh_timer = QTimer(dlg)
    _refresh_timer.setSingleShot(True)
    _refresh_timer.setInterval(150)
    _refresh_timer.timeout.connect(_refresh_from_db)
    if s:
        connect_until_closed(dlg, s.arrivals_changed, _refresh_timer.start)
        connect_until_closed(dlg, s.origin_changed, _refresh_timer.start)

    # Clean up preview marker on close
    def _on_close(_):
        try:
            from .map_dialog import remove_preview_marker
            if _preview_marker[0] is not None:
                remove_preview_marker(_preview_marker[0])
        except Exception:
            pass

    dlg.finished.connect(_on_close)

    dlg.show()
