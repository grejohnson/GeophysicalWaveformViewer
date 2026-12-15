# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
widgets/event_bar.py — Horizontal event list bar above the waveforms.

Shows all origins in the current project as compact cards in a horizontal
scroll area.  The user selects an origin via radio button and clicks
"Load Event" to make it the active event.  Hidden when ≤1 origin exists.
"""
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QScrollArea, QRadioButton,
    QPushButton, QButtonGroup,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt

from .. import state as _st
from .. import theme


# ── Pick-filter restore on Load Event ──────────────────────────────────────────
# effective_filter_desc() round-trip: "BP 1-6 Hz 4p ca", "HP 1 Hz 4p zp",
# "LP 8 Hz 4p ca", "unfiltered" → (fmin, fmax) for the per-slot override.
import re as _re
_FILT_BP = _re.compile(r"^BP\s+([\d.]+)-([\d.]+)\s*Hz")
_FILT_HP = _re.compile(r"^HP\s+([\d.]+)\s*Hz")
_FILT_LP = _re.compile(r"^LP\s+([\d.]+)\s*Hz")


def _parse_filter_desc(s):
    """CSS detection.filter string → (fmin, fmax), or None if unparseable.
    (0.0, 0.0) is an explicit 'unfiltered' per-slot override."""
    if not s:
        return None
    s = str(s).strip()
    if s.startswith("unfiltered"):
        return (0.0, 0.0)
    m = _FILT_BP.match(s)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = _FILT_HP.match(s)
    if m:
        return (float(m.group(1)), 0.0)
    m = _FILT_LP.match(s)
    if m:
        return (0.0, float(m.group(1)))
    return None


def _restore_pick_filters(orid) -> int:
    """Per-lane filter restore: every lane carrying a pick associated to
    *orid* gets the filter that pick was made under (detection-row
    provenance), via the existing per-slot override — lanes without picks
    (e.g. the other 10+ array elements) are left exactly as they are.
    Highest arid (most recent pick) wins when a lane has several picks
    under different filters.  Returns the number of lanes changed."""
    db = _st._db[0]
    if db is None:
        return 0
    try:
        dets = db.get_detection_map()
    except Exception as e:
        print(f"  event_bar: detection map read failed: {e}")
        return 0
    from .. import picks as _pk
    from ..dsp import slot_id
    amap   = _pk._get_assoc_map()
    unique = _st.state.get("unique_traces", [])
    chosen = {}   # sid → (arid, (fmin, fmax), desc)
    for p in _st._db_picks:
        arid = p.get('arid')
        if arid is None or orid not in amap.get(int(arid), set()):
            continue
        det = dets.get(int(arid))
        if not det:
            continue
        band = _parse_filter_desc(det.get('filter'))
        if band is None:
            continue
        t = float(p.get('time', 0.0))
        p_sta, p_chan = str(p.get('sta', '')), str(p.get('chan', ''))
        for tr in unique:
            s = tr.stats
            if s.station != p_sta:
                continue
            tc = str(s.channel)
            # exact chan match, with chanloc-packing tolerance (BHZ00 ↔ BHZ)
            if not (p_chan == tc or p_chan.startswith(tc)
                    or tc.startswith(p_chan)):
                continue
            if not (float(s.starttime) <= t <= float(s.endtime)):
                continue
            sid  = slot_id(tr)
            prev = chosen.get(sid)
            if prev is None or int(arid) >= prev[0]:
                chosen[sid] = (int(arid), band, det.get('filter'))
    changed = []
    for sid, (_arid, band, desc) in chosen.items():
        if _st._slot_filter.get(sid) != band:
            _st._slot_filter[sid] = band
            changed.append(sid)
            print(f"  [EVENT] slot {sid}: restored pick filter '{desc}' "
                  f"→ {band}")
    if changed:
        # Same invalidation path as selection-scoped filtering (_apply_filter)
        _st.state["cache"] = {k: v for k, v in _st.state["cache"].items()
                              if k[0] not in set(changed)}
        if _st.state.get("_last_scale_mode") == "equalize":
            _st.state["_pending_equalize_waveforms"] = True
        else:
            _st.state["_pending_scale_waveforms"] = True
    return len(changed)


def _card_ss():
    """Stylesheet for an event card (QRadioButton) in the current theme."""
    ac = theme.get("EVENT_CARD_ACTIVE")
    r, g, b = theme._hex_to_rgb(ac)
    return (
        f"QRadioButton {{ color: {theme.get('FG_TEXT')}; "
        f"  background: {theme.get('BG_PANEL')}; "
        "  spacing: 4px; border-radius: 3px; "
        "  padding: 2px 8px; }"
        "QRadioButton:checked { "
        f"  background: rgba({r}, {g}, {b}, 45); "
        f"  color: {ac}; "
        f"  border: 1px solid rgba({r}, {g}, {b}, 100); "
        "  border-radius: 3px; }"
        "QRadioButton::indicator { width: 0px; height: 0px; }"
    )


class EventBar(QWidget):
    """Horizontal scrollable event selector bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(52)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(8, 2, 8, 2)
        outer.setSpacing(4)

        # Scrollable area for event cards
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(38)

        self._card_widget = QWidget()
        self._card_layout = QHBoxLayout(self._card_widget)
        self._card_layout.setContentsMargins(0, 0, 0, 0)
        self._card_layout.setSpacing(12)
        self._card_layout.addStretch()
        self._scroll.setWidget(self._card_widget)

        outer.addWidget(self._scroll, stretch=1)

        # Load Event button (gold — distinct from Set/Load Origin(s) toolbar)
        self._load_btn = QPushButton("Load Event")
        self._load_btn.setFont(QFont("Arial", 11))
        self._load_btn.clicked.connect(self._on_load)
        outer.addWidget(self._load_btn)

        # Show All — undo the Load Event partition/zoom (n_show, lanes,
        # x-range) without reloading the project.
        self._all_btn = QPushButton("Show All")
        self._all_btn.setFont(QFont("Arial", 11))
        self._all_btn.setToolTip(
            "Restore the full trace list: show every loaded trace,\n"
            "reset lanes and zoom to the full time extent.")
        self._all_btn.clicked.connect(self._on_show_all)
        outer.addWidget(self._all_btn)

        self._btn_group = QButtonGroup(self)
        self._cards = {}    # orid → QRadioButton
        self._origins = []  # list of origin dicts

        self._apply_theme()
        theme.bus.changed.connect(self._apply_theme)

        self.setVisible(False)

    def _apply_theme(self, _n=None):
        """Apply current-theme stylesheets to the bar, scroll area, button
        and any existing event cards."""
        panel = theme.get("BG_PANEL")
        self.setStyleSheet(
            f"background:{panel}; border-top:1px solid {theme.get('BORDER')};")
        self._scroll.setStyleSheet(
            f"QScrollArea {{ border: 0.4px solid {theme.get('EVENT_BAR_OUTLINE')}; "
            f"  background: {panel}; }}"
            f"QScrollBar:horizontal {{ height: 12px; background: {panel}; }}"
            f"QScrollBar::handle:horizontal {{ background: {theme.get('SCROLLBAR_HANDLE')}; "
            "  border-radius: 3px; min-width: 20px; "
            f"  border: 1px solid {theme.get('SCROLLBAR_HANDLE_BORDER')}; }}"
            "QScrollBar::add-line, QScrollBar::sub-line { width: 0; }")
        self._card_widget.setStyleSheet(f"background:{panel};")
        _btn_bg = theme.get("WARNING")   # gold
        self._load_btn.setStyleSheet(
            f"background:{_btn_bg}; color:{theme.fg_for(_btn_bg)}; "
            "border:none; padding:12px 12px;")
        _all_bg = theme.get("BG_INPUT")
        self._all_btn.setStyleSheet(
            f"background:{_all_bg}; color:{theme.fg_for(_all_bg)}; "
            "border:none; padding:12px 12px;")
        ss = _card_ss()
        for rb in self._cards.values():
            rb.setStyleSheet(ss)

    def refresh(self):
        """Rebuild the event bar from the current DB origins."""
        db = _st._db[0]
        if db is None:
            self.setVisible(False)
            return

        try:
            db.fill_regions()            # Flinn-Engdahl grn for any origin missing it
        except Exception:
            pass
        origins = db.get_origins()
        self._origins = origins

        # Clear existing cards
        for rb in self._cards.values():
            self._btn_group.removeButton(rb)
            rb.deleteLater()
        self._cards.clear()

        # Remove stretch
        while self._card_layout.count():
            item = self._card_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if len(origins) <= 1:
            self.setVisible(False)
            return

        active_orid = _st.state.get("orid")
        mono = QFont("Arial", 11)

        for orig in origins:
            orid = int(orig.get('orid', -1))
            lat  = orig.get('lat', 0.0)
            lon  = orig.get('lon', 0.0)
            t    = orig.get('time', 0.0)

            # Format short time
            try:
                from obspy import UTCDateTime
                t_str = str(UTCDateTime(t))[:16]
            except Exception:
                t_str = f"{t:.0f}"

            lat_s = f"{abs(lat):.1f}{'N' if lat >= 0 else 'S'}"
            lon_s = f"{abs(lon):.1f}{'E' if lon >= 0 else 'W'}"

            # Show preferred magnitude if available
            mag_s = ""
            for _mk in ('mb', 'ms', 'ml'):
                _mv = orig.get(_mk, -999.0)
                if _mv is not None and _mv != -999.0:
                    mag_s = f"  M{_mv:.1f}"
                    break
            if not mag_s and db is not None:
                try:
                    nmags = db.get_netmag_for_origin(orid)
                    if nmags:
                        _m = nmags[0]
                        mag_s = f"  {_m.get('magtype','M')}{_m.get('magnitude',0):.1f}"
                except Exception:
                    pass

            from ..analysis.feregion import region_label
            _reg = region_label(lat, lon, number=False)
            rb = QRadioButton(f"ORID:{orid}  {lat_s} {lon_s}{mag_s}  {t_str}"
                              + (f"  ·  {_reg}" if _reg else ""))
            rb.setFont(mono)
            rb.setStyleSheet(_card_ss())
            if orid == active_orid:
                rb.setChecked(True)
            self._btn_group.addButton(rb, orid)
            self._card_layout.addWidget(rb)
            self._cards[orid] = rb

        self._card_layout.addStretch()
        self.setVisible(True)

    def _on_load(self):
        """Load the checked origin: set event, sort by distance, zoom to
        the time window containing traces that overlap the origin time.

        All state mutations (origin, trace order, n_show, lanes, x-range)
        happen BEFORE a single redraw so nothing fights.
        """
        checked = self._btn_group.checkedId()
        if checked < 0:
            return
        orig = next((o for o in self._origins
                     if int(o.get('orid', -1)) == checked), None)
        if orig is None:
            return

        o_lat  = float(orig.get('lat', 0))
        o_lon  = float(orig.get('lon', 0))
        o_time = float(orig.get('time', 0))
        o_dep  = float(orig.get('depth', 0))

        # ── 1. Set origin state WITHOUT emitting origin_changed yet ──────
        from ..actions import set_event_quiet
        set_event_quiet(lat=o_lat, lon=o_lon, time=o_time, depth=o_dep,
                        orid=checked)

        unique = _st.state.get("unique_traces", [])
        relative = _st.state.get("_align_mode") == "relative"

        if relative and unique:
            # Relative alignment (cluster workflow): the lane layout, trace
            # order, n_show and x-range are the user's aligned view — do NOT
            # partition/hide/rezoom.  Just make the origin active.
            from ..signals import _sigs_ref
            _st.state["_skip_origin_sort"] = True
            s = _sigs_ref()
            if s:
                s.origin_changed.emit()
            _st.state.pop("_skip_origin_sort", None)
            from ..plot.canvas import set_status
            from .. import picks as _pk
            _pk.invalidate_assoc_map()
            _pk.refresh_picks()
            set_status(f"Loaded ORID:{checked}  ·  view preserved "
                       f"(relative align mode)")
            return

        if not unique or o_time == 0:
            # No traces — just emit origin_changed for title/map/picks
            from ..signals import _sigs_ref
            s = _sigs_ref()
            if s:
                s.origin_changed.emit()
            from ..plot.canvas import set_status
            set_status(f"Loaded ORID:{checked}")
            return

        # ── 2. Sort ALL traces by distance to new origin ─────────────────
        from ..dsp import get_distance
        unique.sort(key=lambda tr: (get_distance(tr), tr.stats.station))

        # ── 3. Partition into overlapping / non-overlapping ──────────────
        _margin = 300.0    # seconds of margin around origin time
        overlapping = [
            tr for tr in unique
            if (float(tr.stats.starttime) <= o_time + _margin
                and float(tr.stats.endtime) >= o_time - _margin)
        ]
        non_overlapping = [
            tr for tr in unique
            if tr not in overlapping
        ]

        # ── 4. Reorder: overlapping first, non-overlapping at bottom ─────
        if overlapping:
            unique[:] = overlapping + non_overlapping
            _st.state["n_show"] = len(overlapping)
            if _st.n_show_entry[0] is not None:
                _st.n_show_entry[0].setText(str(len(overlapping)))
            # Set visible lanes to the number of overlapping traces
            _st.VISIBLE_LANES = min(len(overlapping), 10)
            # Update the lanes combo to reflect the new value
            from ..app import _sync_lanes_combo
            _sync_lanes_combo(_st.VISIBLE_LANES)
            _st.state["scroll_pos"] = 0

        # ── 5. Compute x-range: zoom to the event's first arrival ────────
        t0 = t1 = None
        # (a) earliest/latest picks associated to this orid on loaded stations
        try:
            from .. import picks as _pk
            amap = _pk._get_assoc_map()
            a_times = [p['time'] for p in _st._db_picks
                       if p.get('arid') is not None
                       and checked in amap.get(int(p['arid']), set())]
            if a_times:
                t0 = min(a_times) - 60.0
                t1 = max(a_times) + 120.0
        except Exception as e:
            print(f"  event_bar: assoc-pick window failed: {e}")
        # (b) unpicked: predicted first-P at the closest station (cached
        #    TT curves from geiger — ~1 ms after first use)
        if t0 is None and overlapping:
            try:
                from obspy.geodetics import kilometers2degrees
                from ..location.geiger import _tt_from_curve
                d_deg = kilometers2degrees(get_distance(overlapping[0]))
                tts = [_tt_from_curve('iasp91', ph, o_dep, d_deg)
                       for ph in ('P', 'Pn')]
                tts = [tt for tt in tts if tt is not None]
                if tts:
                    t_first = o_time + min(tts)
                    t0 = t_first - 60.0
                    t1 = t_first + 900.0
            except Exception as e:
                print(f"  event_bar: predicted-P window failed: {e}")
        # (c) fallback: previous behavior — full overlapping trace bounds
        if t0 is None:
            if overlapping:
                t0 = min(float(tr.stats.starttime) for tr in overlapping)
                t1 = max(float(tr.stats.endtime)   for tr in overlapping)
            else:
                t0 = o_time - 600
                t1 = o_time + 600

        # ── 6. Set x-range BEFORE redraw so refresh_traces sees it ───────
        pw = _st.state.get("canvas")
        if pw is not None:
            pw.setXRange(t0, t1, padding=0.02)

        # ── 7. Emit origin_changed for title/map/picks, but skip the
        #    redundant sort+redraw in _on_origin_changed — we already did it.
        _st.state["_skip_origin_sort"] = True
        from ..signals import _sigs_ref
        s = _sigs_ref()
        if s:
            s.origin_changed.emit()
        _st.state.pop("_skip_origin_sort", None)

        # ── 7b. Restore the pick-time filter on lanes carrying picks
        #    associated to this origin (per-slot override; other lanes
        #    keep whatever filter they have).
        n_filt = 0
        try:
            n_filt = _restore_pick_filters(checked)
        except Exception as e:
            print(f"  event_bar: pick-filter restore failed: {e}")

        # ── 8. Single redraw with all state finalized ────────────────────
        from ..plot.canvas import redraw
        redraw()

        from ..plot.canvas import set_status
        extra = (f"  ·  {n_filt} lane filter(s) restored" if n_filt else "")
        set_status(f"Loaded ORID:{checked}  ·  sorted by distance  ·  "
                   f"zoomed to event time window{extra}")

    def _on_show_all(self):
        """Undo the Load Event partition: show every loaded trace again,
        restore lanes and zoom out to the full time extent."""
        unique = _st.state.get("unique_traces", [])
        if not unique:
            return
        _st.state["n_show"] = len(unique)
        if _st.n_show_entry[0] is not None:
            _st.n_show_entry[0].setText(str(len(unique)))
        _st.VISIBLE_LANES = min(len(unique), 10)
        from ..app import _sync_lanes_combo
        _sync_lanes_combo(_st.VISIBLE_LANES)
        _st.state["scroll_pos"] = 0

        # Full x-extent (skip in relative align mode — abs times invalid)
        if _st.state.get("_align_mode") != "relative":
            pw = _st.state.get("canvas")
            if pw is not None:
                t0 = min(float(tr.stats.starttime) for tr in unique)
                t1 = max(float(tr.stats.endtime) for tr in unique)
                pw.setXRange(t0, t1, padding=0.02)

        from ..plot.canvas import redraw, set_status
        redraw()
        set_status(f"Showing all {len(unique)} traces")

    def selected_orid(self):
        """Return the currently checked orid, or None."""
        checked = self._btn_group.checkedId()
        return checked if checked >= 0 else None
