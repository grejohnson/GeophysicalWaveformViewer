# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
plot/cursors.py — Interactive cursor overlays and zoom/amplitude controls.

Functions:
  toggle_ref_line()     — movable yellow dashed reference cursor ('l' key)
  toggle_dual_cursor()  — green dual-line region cursor ('d' key)
  toggle_crosshair()    — white crosshair with amplitude readout ('c' key)
  toggle_zoom_mode()    — rubber-band box zoom vs pan mode
  zoom_home()           — reset to full x-range + default y-range
  zoom_out()            — double x-span from center
  amp_up() / amp_down() — global amplitude scale ±50%
  _update_trace_scale() — replot single trace after per-station scale change
"""
from gwv.constants import dbg as _dbg
import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
import pyqtgraph as pg
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..dsp import slot_id, _mk_cache_key, _amp_unit, _fmt_amp, get_max_pts, display_decimate


# ── Helpers ───────────────────────────────────────────────────────────────────

def _visible_traces():
    """Return only the VISIBLE_LANES traces in the current scroll window."""
    from .canvas import _visible_traces as _vt
    return _vt()


def set_status(msg):
    from .canvas import set_status as _ss
    _ss(msg)


# ── Single reference cursor ('l' key) ────────────────────────────────────────

def toggle_ref_line():
    """Toggle a movable yellow dashed reference line on the main waveform plot."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    if _st._ref_line[0] is not None:
        try:
            pw.removeItem(_st._ref_line[0])
        except Exception as e:
            _dbg(2, f"plot.cursors.toggle_ref_line swallowed: {e}")
        _st._ref_line[0] = None
        set_status("Reference cursor removed.")
    else:
        x0, x1 = pw.viewRange()[0]
        cx = (x0 + x1) / 2.0
        line = pg.InfiniteLine(
            pos=cx, angle=90, movable=True,
            pen=pg.mkPen(theme.get("CURSOR_REF"), width=1.5, style=Qt.PenStyle.DashLine),
        )
        def _on_ref_moved():
            try:
                t = UTCDateTime(_st._ref_line[0].value())
                set_status(f"Ref cursor: {str(t)[:19]} UTC")
            except Exception as e:
                _dbg(2, f"plot.cursors._on_ref_moved swallowed: {e}")
        line.sigPositionChanged.connect(_on_ref_moved)
        pw.addItem(line)
        _st._ref_line[0] = line
        _on_ref_moved()


# ── Dual cursor ('d' key) ─────────────────────────────────────────────────────

def _dual_win_texts(t0, t1):
    """Entry texts the dual cursor writes into FK/PSD time fields.
    Absolute alignment: UTC strings.  Relative (t=0) alignment: plain
    seconds — consumers treat them as offsets from each trace's start."""
    if _st.state.get("_align_mode") == "relative":
        return f"{t0:.2f}", f"{t1:.2f}"
    return str(UTCDateTime(t0))[:19], str(UTCDateTime(t1))[:19]


def _on_dual_moved():
    """Called when the 'd' dual cursor moves — syncs FK/Trend and PSD dialog time fields."""
    if _st._dual_region[0] is None:
        return
    t0, t1 = _st._dual_region[0].getRegion()
    ts0, ts1 = _dual_win_texts(t0, t1)
    dur = t1 - t0
    if dur >= 60:
        dur_str = f"{dur/60:.1f} min"
    else:
        dur_str = f"{dur:.1f} s"
    if _st.state.get("_align_mode") == "relative":
        set_status(f"Dual cursor: {ts0} — {ts1} s rel  ({dur_str})")
    else:
        set_status(f"Dual cursor: {ts0} — {ts1}  ({dur_str})")
    for t0w, t1w in list(_st._fk_time_updaters):
        try:
            t0w.setText(ts0)
            t1w.setText(ts1)
        except Exception as e:
            _dbg(2, f"plot.cursors._on_dual_moved swallowed: {e}")


def toggle_dual_cursor():
    """Toggle a green dual-line reference cursor; drives FK/Trend and PSD time windows."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    if _st._dual_region[0] is not None:
        # Opt-in updaters (PSD) fall back to full extent when the cursor
        # goes away — but only if the entries still hold exactly what the
        # cursor last wrote, so hand-typed windows survive.
        try:
            _r0, _r1 = _st._dual_region[0].getRegion()
            _ts0, _ts1 = _dual_win_texts(_r0, _r1)
            for t0w, t1w in list(_st._fk_time_updaters):
                if (t0w.property("clear_on_cursor_delete")
                        and t0w.text() == _ts0 and t1w.text() == _ts1):
                    t0w.clear()
                    t1w.clear()
        except Exception as e:
            _dbg(2, f"plot.cursors.toggle_dual_cursor swallowed: {e}")
        try:
            pw.removeItem(_st._dual_region[0])
        except Exception as e:
            _dbg(2, f"plot.cursors.toggle_dual_cursor swallowed: {e}")
        # The spectrogram panel borrows this cursor as its time window —
        # taking the cursor down closes the panel with it.
        if _st._sgram_region[0] is _st._dual_region[0]:
            _st._sgram_region[0] = None
            if _st._sgram_panel[0] is not None:
                _st._sgram_panel[0].setVisible(False)
        _st._dual_region[0] = None
        set_status("Dual cursor removed.")
    else:
        x0, x1 = pw.viewRange()[0]
        cx   = (x0 + x1) / 2.0
        span = (x1 - x0) / 8.0
        region = pg.LinearRegionItem(
            values=[cx - span, cx + span],
            brush=pg.mkBrush(0, 0, 0, 0),
            pen=pg.mkPen(theme.get("REGION_DUAL_PEN"), width=3.0),
            movable=True,
        )
        region.sigRegionChanged.connect(_on_dual_moved)
        pw.addItem(region)
        _st._dual_region[0] = region
        _on_dual_moved()


# ── Trace-info hover pop-up ───────────────────────────────────────────────────
# Dwell tooltip: hold the mouse still over a lane for ~½ s and a tooltip
# shows the trace's underlying CSS identity — wfid, wftag-linked ORID(s)
# with lat/lon/time, and any arrivals (ARIDs) picked on the slot.

_HOVER = {'pos': None, 'timer': None, 'proxy': None, 'enabled': True,
          'popup': None, 'lane': None, 'shown_at': None}
_HOVER_JITTER_PX = 12   # cursor drift (scene px) tolerated while popup is up


def set_hover_info_enabled(on: bool):
    """View ▸ Trace Tooltips — toggle the dwell tooltip on/off."""
    _HOVER['enabled'] = bool(on)
    if not on:
        if _HOVER['timer'] is not None:
            _HOVER['timer'].stop()
        _hide_hover_popup()
    set_status(f"Trace tooltips {'on' if on else 'off'}")


def install_hover_info(pw):
    """Install the always-on dwell tooltip on the main canvas (called once)."""
    from PySide6.QtCore import QTimer
    t = QTimer(pw)
    t.setSingleShot(True)
    t.setInterval(500)
    t.timeout.connect(_show_hover_info)
    _HOVER['timer'] = t
    _HOVER['proxy'] = pg.SignalProxy(
        pw.scene().sigMouseMoved, rateLimit=20, slot=_on_hover_moved)
    # Any click dismisses the popup (picking, zooming, context menus…)
    pw.scene().sigMouseClicked.connect(lambda *_: _hide_hover_popup())
    # …and so does switching away from GWV (the popup is a top-level
    # window — without this it would float over other apps until the
    # next mouse move over the canvas)
    from PySide6.QtWidgets import QApplication
    QApplication.instance().applicationStateChanged.connect(
        lambda st: (_HOVER['timer'].stop(), _hide_hover_popup())
        if st != Qt.ApplicationState.ApplicationActive else None)


def _hide_hover_popup():
    lbl = _HOVER['popup']
    if lbl is not None and lbl.isVisible():
        lbl.hide()
    _HOVER['lane'] = None


def _lane_at(pos):
    """Visible lane index under scene *pos*, or None (between/off lanes)."""
    pw = _st.state.get("canvas")
    if pw is None:
        return None
    vb = pw.getViewBox()
    if not vb.sceneBoundingRect().contains(pos):
        return None
    vis_idx = int(round(-vb.mapSceneToView(pos).y())) - 1
    if 0 <= vis_idx < len(_visible_traces()):
        return vis_idx
    return None


def _on_hover_moved(event):
    if not _HOVER['enabled']:
        return
    if _st._pick_mode_active[0]:
        # Pick mode: the popup fights the pick phase menu — suppress it
        _HOVER['timer'].stop()
        _hide_hover_popup()
        return
    pw = _st.state.get("canvas")
    if pw is None:
        return
    if not pw.window().isActiveWindow():
        # GWV in the background — never arm the dwell timer (hover events
        # still arrive on macOS even when another app has focus)
        _HOVER['timer'].stop()
        _hide_hover_popup()
        return
    pos = event[0]
    lane_now = _lane_at(pos)

    # Popup showing: stays up only while the cursor rests near where it
    # appeared (small jitter allowed) — moving off, a lane change, leaving
    # the plot or any click dismisses it, and the dwell re-arms at the new
    # spot.  (Same-lane stickiness made it follow nothing with 1–2 tall
    # lanes: the whole canvas is one lane.)
    lbl = _HOVER['popup']
    if lbl is not None and lbl.isVisible():
        _at = _HOVER.get('shown_at')
        if (lane_now == _HOVER['lane'] and _at is not None
                and (pos - _at).manhattanLength() < _HOVER_JITTER_PX):
            return   # still resting — leave it alone
        _hide_hover_popup()

    if lane_now is None:
        _HOVER['pos'] = None
        _HOVER['timer'].stop()
        return
    _HOVER['pos'] = pos
    _HOVER['timer'].start()   # restart the dwell clock on every move


def _show_hover_info():
    from PySide6.QtWidgets import QLabel
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QCursor
    pw = _st.state.get("canvas")
    pos = _HOVER['pos']
    if (pw is None or pos is None or not _HOVER['enabled']
            or _st._pick_mode_active[0]):
        return
    # Never pop over other apps/windows: GWV must be the active window AND
    # the cursor must still be over the canvas right now (the dwell timer
    # can fire after focus moved or the mouse left for another screen).
    if not pw.window().isActiveWindow():
        return
    _vp = pw.viewport() if hasattr(pw, 'viewport') else pw
    if not _vp.rect().contains(_vp.mapFromGlobal(QCursor.pos())):
        return
    lane = _lane_at(pos)
    if lane is None:
        return   # between lanes / below the stack — no popup

    lbl = _HOVER['popup']
    if lbl is None:
        lbl = QLabel(pw, Qt.WindowType.ToolTip
                     | Qt.WindowType.FramelessWindowHint)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        _HOVER['popup'] = lbl
    lbl.setStyleSheet(
        f"QLabel {{ background: {theme.get('BG_PANEL')}; "
        f"color: {theme.get('FG_TEXT')}; "
        f"border: 1px solid {theme.get('BORDER')}; "
        "padding: 5px 8px; }")
    lbl.setText(_hover_info_html(_visible_traces()[lane]))
    lbl.adjustSize()
    lbl.move(QCursor.pos() + QPoint(14, 14))
    lbl.show()
    _HOVER['lane'] = lane
    _HOVER['shown_at'] = pos


def _esc(s) -> str:
    import html
    return html.escape(str(s))


def _hover_info_html(tr) -> str:
    """Build the trace-info tooltip: identity, wfid, wftag ORID(s) with
    origin details, and arrivals picked on this slot."""
    from ..picks import _get_wftag_map, _get_assoc_map

    sid = slot_id(tr)
    name = '.'.join(x for x in (
        (tr.stats.network or '').strip(), tr.stats.station,
        tr.stats.channel, (tr.stats.location or '').strip()) if x)
    t0 = str(UTCDateTime(float(tr.stats.starttime)))[:19]
    t1 = str(UTCDateTime(float(tr.stats.endtime)))[:19]

    lines = [f"<b>{_esc(name)}</b>",
             f"{_esc(t0)} — {_esc(t1[11:])}  ·  "
             f"{tr.stats.sampling_rate:g} Hz"]

    wfid = getattr(tr, '_wfid', None)
    lines.append(f"WFID {int(wfid)}" if wfid else "WFID —")

    # Origins linked to this trace — by wftag provenance (or session-only
    # tr._orid), and by association of the arrivals picked on this slot.
    wftag_orids = set()
    if wfid:
        wftag_orids |= {int(o) for o in _get_wftag_map().get(int(wfid), ())}
    _sess_orid = getattr(tr, '_orid', None)
    if _sess_orid is not None:
        wftag_orids.add(int(_sess_orid))

    _amap = _get_assoc_map()
    _apicks = [p for p in _st._db_picks
               if p.get('slot_id') == sid and p.get('arid') is not None]
    assoc_orids = set()
    for p in _apicks:
        assoc_orids |= {int(o) for o in _amap.get(int(p['arid']), ())}

    orids = wftag_orids | assoc_orids
    # When an event is loaded (active ORID), show only that origin's line
    _active = _st.state.get("orid")
    if _active is not None:
        orids &= {int(_active)}
    db = _st._db[0]
    if orids and db is not None:
        try:
            _by_orid = {int(o['orid']): o for o in db.get_origins()
                        if o.get('orid') is not None}
        except Exception:
            _by_orid = {}
        for orid in sorted(orids):
            _src = ', '.join(s for s, hit in (('wftag', orid in wftag_orids),
                                              ('assoc', orid in assoc_orids))
                             if hit)
            o = _by_orid.get(orid)
            if o is None:
                lines.append(f"ORID {orid}  (origin deleted; {_src})")
                continue
            _ot = str(UTCDateTime(float(o.get('time', 0))))[:19]
            lines.append(
                f"ORID {orid}  ·  {float(o.get('lat', 0)):.3f}°, "
                f"{float(o.get('lon', 0)):.3f}°  ·  {_esc(_ot)}  ·  "
                f"{_esc(o.get('auth', '-'))}  ({_src})")
    elif not orids:
        _all = wftag_orids | assoc_orids
        if _active is not None and _all:
            _s = ','.join(str(o) for o in sorted(_all))
            lines.append(f"no link to active ORID {int(_active)}  "
                         f"·  linked to ORID {_s}")
        else:
            lines.append("no origin link")

    # Arrivals picked on this slot.  When an event is loaded (active ORID),
    # show only that origin's picks — the rest collapse to one summary line.
    # Filter provenance comes from the detection table (arid → filter).
    _dmap = {}
    if db is not None:
        try:
            _dmap = db.get_detection_map()
        except Exception:
            pass
    _show, _n_hidden = _apicks, 0
    if _active is not None:
        _show = [p for p in _apicks
                 if int(_active) in _amap.get(int(p['arid']), ())]
        _n_hidden = len(_apicks) - len(_show)
    for p in sorted(_show, key=lambda p: p.get('time', 0)):
        _pt = str(UTCDateTime(float(p['time'])))[11:23]
        _assoc = sorted(_amap.get(int(p['arid']), ()))
        _tail = ('  →  ORID ' + ','.join(str(o) for o in _assoc)
                 if _assoc else '  (unassociated)')
        _det = _dmap.get(int(p['arid']))
        _filt = (f"  [{_esc(_det['filter'])}]"
                 if _det and _det.get('filter') else '')
        lines.append(f"{_esc(p.get('phase', '?'))}  ARID {p['arid']}  "
                     f"{_esc(_pt)}{_filt}{_tail}")
    if _n_hidden:
        _h_orids = set()
        for p in _apicks:
            if p not in _show:
                _h_orids |= {int(o) for o in _amap.get(int(p['arid']), ())}
        _tail = (' → ORID ' + ','.join(str(o) for o in sorted(_h_orids))
                 if _h_orids else '')
        lines.append(f"+{_n_hidden} other pick(s) not in "
                     f"ORID {int(_active)}{_tail}")

    return ("<span style='font-family:Courier; font-size:9pt; "
            "white-space:pre'>" + "<br>".join(lines) + "</span>")


# ── Crosshair cursor ('c' key) ────────────────────────────────────────────────

def _on_crosshair_moved(event):
    """Update crosshair position and amplitude readout on mouse move."""
    if not _st._crosshair_active[0]:
        return
    pw = _st.state.get("canvas")
    if pw is None:
        return
    pos = event[0]
    vb  = pw.getViewBox()
    if not vb.sceneBoundingRect().contains(pos):
        return

    mp       = vb.mapSceneToView(pos)
    cursor_x = mp.x()
    cursor_y = mp.y()

    _st._crosshair_vline[0].setPos(cursor_x)

    traces  = _visible_traces()
    n       = len(traces)
    if n == 0:
        return

    lane_idx = int(round(-cursor_y)) - 1
    lane_idx = max(0, min(lane_idx, n - 1))
    offset   = -(lane_idx + 1)
    _st._crosshair_hline[0].setPos(offset)

    tr      = traces[lane_idx]
    sta     = tr.stats.station
    cache_k = _mk_cache_key(tr)
    amp_str = ""
    if cache_k in _st.state["cache"]:
        t_full, d_full, _, _ = _st.state["cache"][cache_k]
        if len(t_full) and t_full[0] <= cursor_x <= t_full[-1]:
            amp   = float(np.interp(cursor_x, t_full, d_full))
            unit  = _amp_unit()
            t_utc = str(UTCDateTime(cursor_x))[:19]
            amp_str = f"{sta}  {_fmt_amp(amp)} {unit}   {t_utc}"

    lbl = _st._crosshair_label[0]
    if lbl is not None:
        lbl.setText(amp_str)
        if lane_idx == 0:
            # Top trace: draw label below the line so it isn't clipped
            lbl.anchor = pg.Point(0.0, 0.0)
            lbl.setPos(cursor_x, offset - 0.45)
        else:
            lbl.anchor = pg.Point(0.0, 1.0)
            lbl.setPos(cursor_x, offset + 0.45)


def toggle_crosshair():
    """Toggle a white crosshair cursor with live amplitude readout ('c' key)."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    if _st._crosshair_active[0]:
        for ref in (_st._crosshair_vline, _st._crosshair_hline, _st._crosshair_label):
            if ref[0] is not None:
                try:
                    pw.removeItem(ref[0])
                except Exception as e:
                    _dbg(2, f"plot.cursors.toggle_crosshair swallowed: {e}")
                ref[0] = None
        if _st._crosshair_proxy[0] is not None:
            try:
                _st._crosshair_proxy[0].disconnect()
            except Exception as e:
                _dbg(2, f"plot.cursors.toggle_crosshair swallowed: {e}")
            _st._crosshair_proxy[0] = None
        _st._crosshair_active[0] = False
        set_status("Crosshair removed.")
    else:
        x0, x1 = pw.viewRange()[0]
        cx      = (x0 + x1) / 2.0
        cpen    = pg.mkPen(theme.get("CURSOR_CROSSHAIR"), width=1, style=Qt.PenStyle.DashLine)

        vline = pg.InfiniteLine(pos=cx,  angle=90, movable=False, pen=cpen)
        hline = pg.InfiniteLine(pos=-1,  angle=0,  movable=False, pen=cpen)
        label = pg.TextItem('', color=theme.get("CURSOR_CROSSHAIR"), anchor=(0.0, 1.0))
        label.setFont(QFont("Courier", 9))
        label.setZValue(22)

        for item in (vline, hline, label):
            item.setZValue(22)
            pw.addItem(item)

        _st._crosshair_vline[0]  = vline
        _st._crosshair_hline[0]  = hline
        _st._crosshair_label[0]  = label
        _st._crosshair_proxy[0]  = pg.SignalProxy(
            pw.scene().sigMouseMoved, rateLimit=30, slot=_on_crosshair_moved)
        _st._crosshair_active[0] = True
        set_status("Crosshair: hover over a trace lane — shows amplitude at cursor")


def _retheme_cursors(_n=None):
    """Re-pen any live cursor overlays after a theme toggle — persistent
    pyqtgraph items keep their creation-time pens otherwise."""
    if _st._crosshair_active[0]:
        cpen = pg.mkPen(theme.get("CURSOR_CROSSHAIR"), width=1,
                        style=Qt.PenStyle.DashLine)
        for ref in (_st._crosshair_vline, _st._crosshair_hline):
            if ref[0] is not None:
                ref[0].setPen(cpen)
        if _st._crosshair_label[0] is not None:
            _st._crosshair_label[0].setColor(theme.get("CURSOR_CROSSHAIR"))
    if _st._ref_line[0] is not None:
        _st._ref_line[0].setPen(pg.mkPen(theme.get("CURSOR_REF"), width=1.5,
                                         style=Qt.PenStyle.DashLine))
    if _st._dual_region[0] is not None:
        for ln in _st._dual_region[0].lines:
            ln.setPen(pg.mkPen(theme.get("REGION_DUAL_PEN"), width=3.0))


theme.bus.changed.connect(_retheme_cursors)


# ── Zoom mode ─────────────────────────────────────────────────────────────────

def toggle_zoom_mode():
    """Toggle between rubber-band box zoom (RectMode) and pan (PanMode)."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    _st._in_rect_mode[0] = not _st._in_rect_mode[0]
    vb = pw.getViewBox()

    def _btn_ss(c):
        # Mirror app._btn geometry/bevel so the button doesn't change size
        # (or lose its outline) when toggled.
        top = theme.mix(c, "#ffffff", 0.16)
        bot = theme.mix(c, "#000000", 0.12)
        return (f"background: qlineargradient(x1:0, y1:0, x2:0, y2:1,"
                f" stop:0 {top}, stop:1 {bot});"
                f" color:{theme.fg_for(c)};"
                f" border:0.5px solid {theme.get('OUTLINE')};"
                f" border-radius:4px; padding:6px 4px; min-width:22px;")

    if _st._in_rect_mode[0]:
        vb.setMouseMode(pg.ViewBox.RectMode)
        if _st._zoom_btn[0]:
            _st._zoom_btn[0].setStyleSheet(_btn_ss(theme.get("ZOOM_MODE_ACTIVE")))
    else:
        vb.setMouseMode(pg.ViewBox.PanMode)
        if _st._zoom_btn[0]:
            _st._zoom_btn[0].setStyleSheet(_btn_ss(theme.get("BG_INPUT")))


def zoom_home():
    """Reset to full x-range, default y-range, and baseline amplitude scaling.

    Re-runs the last active scale mode (Normalize/Relative), which also
    clears manual amplitude tweaks (A+/A−, Ctrl+wheel, box amp zoom).
    """
    pw = _st.state.get("canvas")
    if not pw:
        return
    if _st.state["xlim_global"]:
        pw.setXRange(*_st.state["xlim_global"], padding=0)
    pw.setYRange(-(_st.VISIBLE_LANES + 0.5), -0.5, padding=0)
    if _st.state.get("_last_scale_mode") == "relative":
        scale_waveforms()
    else:
        equalize_waveforms()


def zoom_in():
    """Halve the current x-span from its center."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    x0, x1 = pw.viewRange()[0]
    center = (x0 + x1) / 2.0
    quarter = (x1 - x0) / 4.0
    pw.setXRange(center - quarter, center + quarter, padding=0)


def zoom_out():
    """Double the current x-span from its center, clamped to xlim_global."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    x0, x1 = pw.viewRange()[0]
    center  = (x0 + x1) / 2.0
    half    = (x1 - x0)
    new_x0  = center - half
    new_x1  = center + half
    if _st.state["xlim_global"]:
        new_x0 = max(new_x0, _st.state["xlim_global"][0])
        new_x1 = min(new_x1, _st.state["xlim_global"][1])
    pw.setXRange(new_x0, new_x1, padding=0)


# ── Amplitude scale ───────────────────────────────────────────────────────────

def _is_infrasound(tr):
    """Return True if this trace is an infrasound channel (SEED char[1] == 'D')."""
    from ..constants import is_pressure_chan
    return is_pressure_chan(tr.stats.channel)


def _collect_peaks(all_traces):
    """Return ({slot_id: 99th-pct peak}, n_known) for all loaded traces.

    Peaks come from the processing cache when available (and are memoized
    into _st._trace_peaks keyed by the cache key), else from a memo whose
    stored key matches the trace's CURRENT cache key.  Memos survive cache
    eviction, so a per-slot filter change on N traces only requires
    reprocessing those N slots — every other peak is already known.

    n_known counts traces with ANY peak source (including flat traces with
    peak 0) — callers check n_known == len(all_traces) for completeness.
    The peaks dict excludes zero peaks (they can't be scaled).
    """
    from .canvas import dc_mean
    peaks = {}
    n_known = 0
    for tr in all_traces:
        sid     = slot_id(tr)
        cache_k = _mk_cache_key(tr)
        entry   = _st.state["cache"].get(cache_k)
        if entry is not None:
            d_full = entry[1]
            if len(d_full) == 0:
                peak = 0.0
            else:
                # Demean so a raw-data DC offset doesn't inflate the peak
                # (which made high-DC traces autoscale to near-invisible
                # signal amplitudes).
                peak = float(np.percentile(np.abs(d_full - dc_mean(cache_k)),
                                           99.99))
            _st._trace_peaks[sid] = (cache_k, peak)
        else:
            memo = _st._trace_peaks.get(sid)
            if memo is None or memo[0] != cache_k:
                continue        # peak unknown under current settings
            peak = memo[1]
        n_known += 1
        if peak > 0:
            peaks[sid] = peak
    return peaks, n_known


def _peaks_missing_traces():
    """Traces whose display peak is UNKNOWN under current settings — neither
    a cache entry nor a valid memo exists for their current cache key.
    Only these need worker processing before group scales can finalize."""
    out = []
    for tr in _st.state.get("unique_traces", []):
        cache_k = _mk_cache_key(tr)
        if cache_k in _st.state["cache"]:
            continue
        memo = _st._trace_peaks.get(slot_id(tr))
        if memo is not None and memo[0] == cache_k:
            continue
        out.append(tr)
    return out


def _recompute_scales_from_cache(equalize=False):
    """Recompute per-slot display scales from the peaks cached so far.

    Proportional within each (phenomenology, effective filter band) group —
    seismic vs infrasound, further split by per-slot filter override vs the
    global band — unless equalize=True, in which case each trace fills its
    own lane.  The filter split matters when a SUBSET of traces is filtered
    ('f' / Apply on a selection): a 0.01–1 Hz bandpassed trace normalized
    against raw full-band neighbors either vanishes or fills the window;
    relative amplitudes are only comparable between identically-processed
    traces.  With no per-slot filters every trace shares the global band,
    so grouping reduces to the old seismic/infrasound split.
    Display-only: physical values in the cache are never touched, so the
    crosshair readout and info-ruler labels stay numerically true.

    Only mutates scales when at least one peak is available — never replaces
    sane scales with the raw 1.0 default.  Manual per-slot tweaks
    (Ctrl+wheel, box amplitude zoom) are re-applied on top so provisional
    re-runs during a pending rescale don't stomp them; explicit
    Normalize/Relative Amp clears them (see scale_waveforms).

    Returns True when every loaded trace's peak is known — from the cache
    or a valid memo (scaling is final).  Completeness counts peak SOURCES,
    not positive peaks — a flat/dead trace (peak 0) must not leave the
    pending flag stuck forever.
    """
    all_traces = _st.state.get("unique_traces", [])
    if not all_traces:
        return True

    peaks, n_known = _collect_peaks(all_traces)
    if not peaks:
        return False

    _st._trace_scales.clear()

    if equalize:
        for sid, peak in peaks.items():
            _st._trace_scales[sid] = 0.4 / peak
    else:
        def _eff_filter(sid):
            # Same precedence as dsp._mk_cache_key: per-slot override wins,
            # else the global filter entries.
            f = _st._slot_filter.get(sid)
            return f if f else (_st.state.get("freqmin", 0.0),
                                _st.state.get("freqmax", 0.0))
        groups = {}
        for tr in all_traces:
            sid = slot_id(tr)
            if sid not in peaks:
                continue
            gkey = (_is_infrasound(tr), _eff_filter(sid))
            groups.setdefault(gkey, {})[sid] = peaks[sid]
        for group_peaks in groups.values():
            group_max = max(group_peaks.values())
            if group_max > 0:
                for sid in group_peaks:
                    _st._trace_scales[sid] = 0.4 / group_max

    # Re-apply manual user tweaks on top of the recomputed auto scales
    for sid, factor in _st._manual_scales.items():
        if sid in _st._trace_scales:
            _st._trace_scales[sid] *= factor

    # Completeness = every trace has a peak SOURCE (cache entry or valid
    # memo), not necessarily a positive peak — a flat/dead trace must not
    # leave the pending flag stuck forever.
    return n_known == len(all_traces)


def scale_waveforms():
    """Scale loaded traces proportionally within each phenomenological group.

    Seismic and infrasound channels are scaled independently — the loudest
    trace in each group fills ±0.4 of its lane, preserving relative amplitudes
    within the group.  Scaling between groups is independent so neither
    drowns out the other.

    If some traces are not yet cached, a pending flag is set and
    canvas.refresh_traces() re-runs the provisional proportional scaling on
    every worker tick until all traces are ready — drawn traces are always
    correctly proportioned relative to each other.
    """
    from .canvas import ensure_cached, refresh_traces
    all_traces = _st.state.get("unique_traces", [])
    if not all_traces:
        return

    # Only process traces whose peak is unknown under current settings —
    # memoized peaks cover everything else, so e.g. deleting a lane or
    # filtering 3 selected traces never reprocesses the whole dataset.
    ensure_cached(_peaks_missing_traces())

    # Explicit rescale: user tweaks and A+/A− are intentionally reset here
    # (the provisional re-runs in refresh_traces preserve them).
    _st._trace_scale[0] = 1.0
    _st._manual_scales.clear()
    _st.state["_last_scale_mode"] = "relative"
    if not _recompute_scales_from_cache(equalize=False):
        _st.state["_pending_scale_waveforms"] = True
        if not _st._trace_scales:
            # Nothing cached yet — return WITHOUT refresh_traces() so no
            # placeholder line items are created before redraw() has had a
            # chance to run build_figure() (which sets the x-range and
            # disables autorange).  refresh_traces() re-runs the provisional
            # scaling on every worker tick once data starts arriving.
            return

    refresh_traces()


def equalize_waveforms():
    """Scale each trace independently so it fills its own lane (±0.4).

    Every trace fills its lane regardless of absolute amplitude.
    Physical values in the cache are unchanged.

    If some traces are not yet cached, a pending flag is set and
    canvas.refresh_traces() re-runs the provisional scaling on every worker
    tick until all traces are ready.
    """
    from .canvas import ensure_cached, refresh_traces
    all_traces = _st.state.get("unique_traces", [])
    if not all_traces:
        return

    # Only process traces whose peak is unknown — see scale_waveforms().
    ensure_cached(_peaks_missing_traces())

    # Explicit rescale: user tweaks and A+/A− are intentionally reset here
    _st._trace_scale[0] = 1.0
    _st._manual_scales.clear()
    _st.state["_last_scale_mode"] = "equalize"
    if not _recompute_scales_from_cache(equalize=True):
        _st.state["_pending_equalize_waveforms"] = True
        if not _st._trace_scales:
            # Nothing cached yet — see scale_waveforms() for why we must not
            # call refresh_traces() before build_figure() has run.
            return

    refresh_traces()


def amp_up():
    """Increase waveform amplitude display scale by 50% and refresh in place."""
    # Cap was 10.0 when raw DC offsets marched traces out of their lanes;
    # display DC centering fixed that, so allow deep amplitude zooms.
    _st._trace_scale[0] = min(_st._trace_scale[0] * 1.5, 1000.0)
    from .canvas import refresh_traces
    refresh_traces()


def amp_down():
    """Decrease waveform amplitude display scale by 33% and refresh in place."""
    _st._trace_scale[0] = max(_st._trace_scale[0] / 1.5, 0.001)
    from .canvas import refresh_traces
    refresh_traces()


def _update_trace_scale(sid):
    """Replot a single trace after its per-trace scale changed — no full redraw."""
    pw = _st.state.get("canvas")
    cache_k = _mk_cache_key(sid)
    if not pw or cache_k not in _st.state["cache"] or sid not in _st.state["lines"]:
        return
    item = _st.state["lines"][sid]
    if item is None:
        return
    t_full, d_full, t_dec, d_dec = _st.state["cache"][cache_k]
    if len(t_full) == 0:
        return
    xlim = pw.viewRange()[0]
    if xlim and xlim[0] != xlim[1]:
        buf = (xlim[1] - xlim[0]) * 0.1
        if t_full[0] >= xlim[0] - buf and t_full[-1] <= xlim[1] + buf:
            td, dd = t_dec, d_dec
        else:
            mask = (t_full >= xlim[0] - buf) & (t_full <= xlim[1] + buf)
            tv, dv = t_full[mask], d_full[mask]
            if len(tv) == 0:
                return
            td, dd = display_decimate(tv, dv, get_max_pts())
    else:
        td, dd = t_dec, d_dec
    if len(td) == 0:
        return
    offset = _st.state["offsets"].get(sid, 0)
    scale  = _st._trace_scales.get(sid, 1.0) * _st._trace_scale[0]
    from .canvas import lane_y
    item.setData(td, lane_y(cache_k, td, dd, scale, offset, xlim))
