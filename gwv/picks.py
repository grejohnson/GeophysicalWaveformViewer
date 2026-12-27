# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
picks.py — Click-to-pick system.

Pick mode ('p' key):
  • Left-click on a trace lane → place a pick at that time
  • Right-click an existing pick → Edit / Delete context menu
  • Ctrl+Z → undo last pick action (10 deep)

Pick appearance: white vertical InfiniteLine + white box TextItem with
black phase label text.

All picks are DB-backed arrivals stored in _db_picks.  The DB is always
present (in-memory temp DB when no project is open, file-backed when a
project is open).
"""

from gwv.constants import dbg as _dbg
import numpy as np
from PySide6.QtWidgets import QMenu, QDialog, QVBoxLayout, QHBoxLayout, \
    QLabel, QPushButton, QDoubleSpinBox, QComboBox, QWidget
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
import pyqtgraph as pg
from obspy import UTCDateTime

from . import state as _st
from . import theme
from .constants import SEISMIC_PHASES, INFRASOUND_PHASES, SEISMIC_CHANNEL_PREFIXES


# ── Pick rendering constants (rebuilt on theme change) ────────────────────────
_PICK_Z = 30   # above traces and cursors

def _rebuild_pick_style(_n=None):
    """(Re)build theme-dependent pens/brushes. Identity comparisons on the
    _PICK_BG_* brushes elsewhere in this module stay valid because each draw
    pass selects and compares within one theme generation."""
    global _PICK_PEN, _PICK_LABEL_COLOR, _PICK_LABEL_BG
    global _PICK_BG_ACTIVE_ORID, _PICK_BG_OTHER_ORID, _PICK_BG_UNASSOCIATED
    _PICK_PEN         = pg.mkPen(theme.get("PICK_LINE"), width=1.5)
    _PICK_LABEL_COLOR = theme.get("PICK_LABEL_FG")
    _PICK_LABEL_BG    = pg.mkBrush(theme.get("PICK_LABEL_BG"))
    # Association-colored pick backgrounds (engaged only when an origin is loaded)
    _PICK_BG_ACTIVE_ORID  = pg.mkBrush(*theme.rgba("PICK_ASSOC_ACTIVE"))   # associated to active origin
    _PICK_BG_OTHER_ORID   = pg.mkBrush(*theme.rgba("PICK_ASSOC_OTHER"))    # associated to different origin
    _PICK_BG_UNASSOCIATED = pg.mkBrush(*theme.rgba("PICK_UNASSOC"))        # not associated to any origin

_rebuild_pick_style()
theme.bus.changed.connect(_rebuild_pick_style)


# ── Phase list helpers ────────────────────────────────────────────────────────

def _phase_list_for_channel(chan: str) -> list[str]:
    """Return all pickable phases for a channel, native phenomenology first.

    Both seismic and infrasound phases are offered on every channel —
    ground-coupled infrasound on seismic sensors (and vice versa) are
    legitimate expert picks; the locator dispatches by phase name, not
    channel, so mixed picks locate correctly.
    """
    if _phenom_for_channel(chan) == 'seismic':
        base = list(SEISMIC_PHASES) + list(INFRASOUND_PHASES)
    else:
        base = list(INFRASOUND_PHASES) + list(SEISMIC_PHASES)
    base += _st._custom_phases.get('seismic', [])
    base += _st._custom_phases.get('infrasound', [])
    # De-dup while preserving order ('?' appears in both lists)
    seen = set()
    return [p for p in base if not (p in seen or seen.add(p))]


def _phenom_for_channel(chan: str) -> str:
    """Phenomenology used only for phase-menu ordering / default selection.

    Known seismic prefixes → seismic.  Everything else falls through to the
    same heuristic as dsp._is_infrasound_channel (2nd char 'D' = pressure),
    so unrecognized codes default seismic-first, consistent with the rest
    of GWV.  Both phase lists are always offered regardless.
    """
    if chan and any(chan.startswith(p) for p in SEISMIC_CHANNEL_PREFIXES):
        return 'seismic'
    from .dsp import _is_infrasound_channel
    return 'infrasound' if _is_infrasound_channel(chan) else 'seismic'


def _fm_sense(fm):
    from .analysis.focmec import fm_to_sense
    return fm_to_sense(fm)


def _fm_suffix(sense) -> str:
    from .analysis.focmec import label_suffix
    return label_suffix(sense)


def _add_combo_header(combo, text: str):
    """Append a disabled, dimmed section-header row to a QComboBox."""
    combo.addItem(f"—— {text} ——")
    it = combo.model().item(combo.count() - 1)
    it.setEnabled(False)
    it.setForeground(theme.qcolor("FG_DIM"))


def populate_phase_combo(combo, chan: str):
    """Fill a phase QComboBox with semantically grouped phases under disabled
    header rows. Custom phases are appended under their own header.
    Selects the first real phase."""
    from .constants import SEISMIC_PHASE_GROUPS, INFRASOUND_PHASE_GROUPS
    combo.clear()
    phenom = _phenom_for_channel(chan)
    # Native phenomenology's groups first (default selection), then the
    # other's — experts may pick either type on any channel (e.g. ground-
    # coupled infrasound on a seismic sensor).
    if phenom == 'seismic':
        groups = SEISMIC_PHASE_GROUPS + INFRASOUND_PHASE_GROUPS
    else:
        groups = INFRASOUND_PHASE_GROUPS + SEISMIC_PHASE_GROUPS
    seen = set()
    for gname, gphases in groups:
        gp = [p for p in gphases if p not in seen]   # '?' is in both lists
        if not gp:
            continue
        seen.update(gp)
        _add_combo_header(combo, gname)
        for p in gp:
            combo.addItem(p)
    custom = (_st._custom_phases.get('seismic', [])
              + _st._custom_phases.get('infrasound', []))
    custom = [p for p in custom if p not in seen]
    if custom:
        _add_combo_header(combo, "Custom")
        for p in custom:
            combo.addItem(p)
    for i in range(combo.count()):
        if combo.model().item(i).isEnabled():
            combo.setCurrentIndex(i)
            break


# ── Toggle pick mode ─────────────────────────────────────────────────────────

def toggle_pick_mode():
    """Toggle pick mode on/off ('p' key)."""
    _st._pick_mode_active[0] = not _st._pick_mode_active[0]
    active = _st._pick_mode_active[0]
    btn = _st._pick_btn[0]
    if btn is not None:
        if active:
            c = theme.get("PICK_MODE_ACTIVE")
            btn.setStyleSheet(
                f"background:{c}; color:{theme.fg_for(c)}; border:none; padding:4px 10px;")
        else:
            c = theme.get("BG_INPUT")
            btn.setStyleSheet(
                f"background:{c}; color:{theme.fg_for(c)}; border:none; padding:4px 10px;")

    pw = _st.state.get("canvas")
    if pw is None:
        return
    if active:
        # Kill the dwell tooltip immediately — it interferes with the
        # pick phase menu (hover suppression handles subsequent moves).
        try:
            from .plot.cursors import _hide_hover_popup, _HOVER
            if _HOVER['timer'] is not None:
                _HOVER['timer'].stop()
            _hide_hover_popup()
        except Exception as e:
            _dbg(1, f"picks.toggle_pick_mode tooltip hide: {e}")
        pw.setCursor(Qt.CursorShape.CrossCursor)
        # Connect mouse press to pick handler (use scene click)
        if _st._pick_click_proxy[0] is None:
            _st._pick_click_proxy[0] = pg.SignalProxy(
                pw.scene().sigMouseClicked,
                rateLimit=60,
                slot=_on_canvas_click,
            )
        _add_pick_cursor(pw)
        from .plot.canvas import set_status
        set_status("Pick mode ON — left-click to place pick, right-click pick to edit")
    else:
        pw.setCursor(Qt.CursorShape.ArrowCursor)
        if _st._pick_click_proxy[0] is not None:
            try:
                _st._pick_click_proxy[0].disconnect()
            except Exception as e:
                _dbg(1, f"picks.toggle_pick_mode swallowed: {e}")
            _st._pick_click_proxy[0] = None
        _remove_pick_cursor(pw)
        from .plot.canvas import set_status
        set_status("Pick mode OFF")
    # Sync drag-line movability across all existing picks
    for _p in _st._db_picks:
            _dl = _p.get('drag_line')
            if _dl is not None:
                try:
                    _dl.setMovable(active)
                except Exception:
                    pass

# ── Pick-mode cursor (vertical line + time readout) ───────────────────────────

def _add_pick_cursor(pw):
    """Vertical line + hh:mm:ss.sss readout that follows the mouse in pick mode."""
    from .plot.canvas import contrast_color
    color = contrast_color()
    vline = pg.InfiniteLine(pos=pw.viewRange()[0][0], angle=90, movable=False,
                            pen=pg.mkPen(color, width=1, style=Qt.PenStyle.DashLine))
    label = pg.TextItem('', color=color, anchor=(0.0, 1.0))
    label.setFont(QFont("Courier", 11))
    for item in (vline, label):
        item.setZValue(_PICK_Z - 1)   # just below pick markers
        pw.addItem(item)
    _st._pick_cursor_vline[0] = vline
    _st._pick_cursor_label[0] = label
    _st._pick_move_proxy[0] = pg.SignalProxy(
        pw.scene().sigMouseMoved, rateLimit=30, slot=_on_pick_cursor_moved)


def _remove_pick_cursor(pw):
    for ref in (_st._pick_cursor_vline, _st._pick_cursor_label):
        if ref[0] is not None:
            try:
                pw.removeItem(ref[0])
            except Exception as e:
                _dbg(1, f"picks._remove_pick_cursor swallowed: {e}")
            ref[0] = None
    if _st._pick_move_proxy[0] is not None:
        try:
            _st._pick_move_proxy[0].disconnect()
        except Exception as e:
            _dbg(1, f"picks._remove_pick_cursor swallowed: {e}")
        _st._pick_move_proxy[0] = None


def _on_pick_cursor_moved(event):
    """Track the mouse with the pick-mode vertical line and time readout."""
    if not _st._pick_mode_active[0]:
        return
    pw = _st.state.get("canvas")
    vline = _st._pick_cursor_vline[0]
    label = _st._pick_cursor_label[0]
    if pw is None or vline is None or label is None:
        return
    pos = event[0]
    vb  = pw.getViewBox()
    if not vb.sceneBoundingRect().contains(pos):
        return
    mp = vb.mapSceneToView(pos)
    x, y = mp.x(), mp.y()
    vline.setPos(x)
    try:
        t = UTCDateTime(x)
        label.setText(f"{t.hour:02d}:{t.minute:02d}:{t.second:02d}"
                      f".{t.microsecond // 1000:03d}")
    except Exception:
        label.setText('')
    label.setPos(x, y)


# ── Canvas click handler ──────────────────────────────────────────────────────

def _on_canvas_click(event):
    """Handle mouse clicks in pick mode."""
    if not _st._pick_mode_active[0]:
        return
    ev = event[0]
    pw = _st.state.get("canvas")
    if pw is None:
        return

    # Check for right-click on existing pick first
    if ev.button() == Qt.MouseButton.RightButton:
        from .constants import DEBUG
        if DEBUG:
            print("  [PICK] right-click received, calling _handle_right_click")
        try:
            _handle_right_click(ev, pw)
        except Exception as e:
            print(f"  [PICK] RIGHT-CLICK EXCEPTION: {e}")
            import traceback; traceback.print_exc()
        return

    if ev.button() != Qt.MouseButton.LeftButton:
        return

    pos = ev.scenePos()
    vb  = pw.getViewBox()
    if not vb.sceneBoundingRect().contains(pos):
        return

    mp       = vb.mapSceneToView(pos)
    pick_x   = mp.x()
    pick_y   = mp.y()

    # Determine which trace lane was clicked
    from .plot.canvas import _visible_traces
    traces = _visible_traces()
    if not traces:
        return

    vis_idx  = int(round(-pick_y)) - 1
    vis_idx  = max(0, min(vis_idx, len(traces) - 1))
    tr       = traces[vis_idx]
    sta      = tr.stats.station
    chan     = tr.stats.channel

    # Relative alignment: click x is display coords — convert to epoch
    _shift = getattr(tr, '_time_shift', 0.0)
    if _shift:
        pick_x = pick_x + _shift

    # Show phase selection popup
    phase, uncertainty, first_motion = _phase_popup(pw, ev.screenPos(), chan,
                                                    sta=sta, t=pick_x)
    if phase is None:
        return   # user cancelled

    # Convert visible-window index to absolute index in unique_traces
    from .dsp import slot_id as _slot_id
    v        = _st.state.get("scroll_pos", 0)
    lane_idx = vis_idx + v
    _place_pick(sta, chan, pick_x, phase, uncertainty, lane_idx,
                slot=_slot_id(tr), first_motion=first_motion)


def _handle_right_click(ev, pw):
    """Right-click: check if near an existing pick and show context menu."""
    pos = ev.scenePos()
    vb  = pw.getViewBox()
    if not vb.sceneBoundingRect().contains(pos):
        return
    mp      = vb.mapSceneToView(pos)
    click_x = mp.x()
    click_y = mp.y()

    # Determine which lane was clicked
    from .plot.canvas import _visible_traces
    from .dsp import slot_id as _slot_id
    v = _st.state.get("scroll_pos", 0)
    vis_idx = int(round(-click_y)) - 1
    traces = _visible_traces()
    clicked_sid = None
    if 0 <= vis_idx < len(traces):
        clicked_sid = _slot_id(traces[vis_idx])

    # Apply time shift for relative alignment
    display_x = click_x
    if clicked_sid is not None:
        tr = traces[vis_idx]
        _shift = getattr(tr, '_time_shift', 0.0)
        if _shift:
            click_x = display_x + _shift  # convert back to epoch for matching

    # Find closest pick within tolerance on the CLICKED LANE
    xlim   = pw.viewRange()[0]
    tol    = (xlim[1] - xlim[0]) * 0.005   # 0.5% of view width

    from .constants import DEBUG
    n_picks = len(_st._db_picks)
    # The clicked lane index (absolute, not visible-window)
    clicked_lane = vis_idx + v

    if DEBUG:
        print(f"  [PICK] click_x={click_x:.3f}  clicked_lane={clicked_lane}  "
              f"clicked_sid={clicked_sid}  tol={tol:.3f}  n_picks={n_picks}")

    # Resolve the station on the clicked lane
    clicked_sta = None
    if 0 <= vis_idx < len(traces):
        clicked_sta = traces[vis_idx].stats.station

    # The pick's GUI tick item stores its y-position.  Compare that to
    # the clicked lane's y-offset to match visually — this is immune to
    # stale lane_idx / slot_id values after sorts and reloads.

    target = None
    for pick in _st._db_picks:
        dt = abs(pick['time'] - click_x)
        if dt > tol:
            continue
        # Check if the pick is rendered on the clicked lane.
        # A lane spans offset ± 0.5, so check if the tick baseline
        # falls within the same lane as the click.
        tick_item = pick.get('item')
        if tick_item is not None:
            try:
                tick_y = tick_item.yData[0]  # baseline y of the tick
                # Both tick and click should round to the same lane index
                pick_lane_from_y = int(round(-tick_y)) - 1
                click_lane_from_y = vis_idx
                if pick_lane_from_y != click_lane_from_y:
                    if DEBUG:
                        print(f"  [PICK]   REJECTED: pick_lane={pick_lane_from_y} "
                              f"!= click_lane={click_lane_from_y} "
                              f"(sta={pick.get('sta')})")
                    continue
            except Exception:
                pass
        else:
            # Pick not currently rendered — fall back to station match
            clicked_sta = traces[vis_idx].stats.station if vis_idx < len(traces) else None
            if clicked_sta and pick.get('sta') != clicked_sta:
                continue
        if DEBUG:
            print(f"  [PICK]   MATCHED: sta={pick.get('sta')} dt={dt:.3f}")
        target = pick
        break

    if target is None:
        if DEBUG:
            print("  [PICK]   NO MATCH found")
        return

    _show_pick_context_menu(target, _st._db_picks, ev.screenPos(), pw)


# ── First-motion (polarity) combo ─────────────────────────────────────────────

def station_has_horizontals(sta, t=None):
    """True if a horizontal (N/E/1/2, not pressure) channel of *sta* is
    loaded (covering epoch *t* when given)."""
    for tr in _st.state.get("unique_traces", []):
        if tr.stats.station != sta:
            continue
        ch = tr.stats.channel
        if len(ch) < 3 or ch[1].upper() == 'D' or ch[2].upper() not in 'NE12':
            continue
        if t is None or (tr.stats.starttime.timestamp <= t <= tr.stats.endtime.timestamp):
            return True
    return False


def fill_fm_combo(cb, current=None, phase=None, chan='', has_horizontals=True):
    """(Re)fill a first-motion combo with only the senses readable for this
    pick (focmec.allowed_senses).  A stored *current* value outside that set
    stays listed — marked — so no analyst polarity silently disappears."""
    from .analysis.focmec import SENSE_CHOICES, allowed_senses
    ok = (set(allowed_senses(phase, chan, has_horizontals))
          if phase is not None else {c for c, _ in SENSE_CHOICES})
    cur = current or ''
    cb.blockSignals(True)
    cb.clear()
    for code, text in SENSE_CHOICES:
        if code in ok:
            cb.addItem(text, code)
        elif code == cur:
            cb.addItem(f"{text}  (not readable for this pick)", code)
    cb.setCurrentIndex(max(0, cb.findData(cur)))
    cb.blockSignals(False)
    if phase is not None and ok == {''}:
        cb.setToolTip("No first motion can be read for this pick: P needs a\n"
                      "vertical channel; SH/SV need the station's horizontals;\n"
                      "other phases and pressure channels have none.")


def _fm_combo(current=None, phase=None, chan='', has_horizontals=True):
    """Combo of first-motion senses (FOCMEC characters; '' = none), limited
    to what is readable for *phase* on *chan* when a phase is given."""
    cb = QComboBox()
    _bg = theme.get("BG_INPUT")
    _fg = theme.fg_for(_bg)
    cb.setStyleSheet(
        f"QComboBox {{ background:{_bg}; color:{_fg}; border:none; padding:2px; }}"
        f"QComboBox QAbstractItemView {{ background:{_bg}; color:{_fg}; }}")
    cb.setFont(QFont("Arial", 11))
    cb.setToolTip("First motion for focal mechanisms (FOCMEC convention,\n"
                  "facing the station with your back to the event).\n"
                  "P on the vertical; SH on the transverse; SV on the radial.")
    fill_fm_combo(cb, current, phase, chan, has_horizontals)
    return cb


# ── Phase popup ───────────────────────────────────────────────────────────────

def _phase_popup(pw, screen_pos, chan: str, sta=None, t=None) -> tuple:
    """
    Show a small popup for phase selection.
    Returns (phase_str, uncertainty_or_None, first_motion_or_None), or
    (None, None, None) on cancel.
    """
    phenom = _phenom_for_channel(chan)

    dlg = QDialog(pw.window())
    dlg.setWindowTitle("Set Phase")
    dlg.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')}; "
        f"border:1px solid {theme.get('BORDER')};")
    dlg.resize(200, 300)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(6, 6, 6, 6)
    lay.setSpacing(4)

    lbl = QLabel(f"Phase  ({phenom})")
    lbl.setFont(QFont("Arial", 11, QFont.Weight.Bold))
    lbl.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    lay.addWidget(lbl)

    combo = QComboBox()
    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    combo.setStyleSheet(
        f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}"
        f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; }}"
    )
    combo.setFont(QFont("Arial", 12))
    populate_phase_combo(combo, chan)
    lay.addWidget(combo)

    # Uncertainty row
    unc_row = QWidget()
    unc_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    ur = QHBoxLayout(unc_row)
    ur.setContentsMargins(0, 0, 0, 0)
    ur.addWidget(QLabel("±"))
    unc_spin = QDoubleSpinBox()
    unc_spin.setRange(0.0, 60.0)
    unc_spin.setSingleStep(0.1)
    unc_spin.setDecimals(2)
    unc_spin.setValue(0.0)
    unc_spin.setSpecialValueText("none")
    unc_spin.setStyleSheet(
        f"QDoubleSpinBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}")
    unc_spin.setFont(QFont("Arial", 12))
    ur.addWidget(unc_spin)
    ur.addWidget(QLabel("s"))
    lay.addWidget(unc_row)

    # First motion (seismic only — feeds Analyze ▸ First-Motion Mechanism)
    fm_cb = None
    if phenom == 'seismic':
        lay.addWidget(QLabel("First motion"))
        _has_h = station_has_horizontals(sta, t) if sta else True
        fm_cb = _fm_combo(phase=combo.currentText(), chan=chan, has_horizontals=_has_h)
        lay.addWidget(fm_cb)
        # only the senses readable for the chosen phase on this channel
        combo.currentTextChanged.connect(
            lambda ph: fill_fm_combo(fm_cb, fm_cb.currentData(), ph, chan, _has_h))

    # Custom phase button
    custom_btn = QPushButton("+ Custom phase…")
    custom_btn.setStyleSheet(
        f"background:{_in_bg}; color:{theme.get('FG_DIM')}; border:none; padding:3px;")
    custom_btn.setFont(QFont("Arial", 10))

    def _add_custom():
        from PySide6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(
            dlg, "Custom Phase", f"New {phenom} phase name:")
        if ok and text.strip():
            phase_name = text.strip()
            _st._custom_phases[phenom].append(phase_name)
            combo.addItem(phase_name)
            combo.setCurrentText(phase_name)

    custom_btn.clicked.connect(_add_custom)
    lay.addWidget(custom_btn)

    # OK / Cancel
    btn_row = QWidget(); btn_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    br = QHBoxLayout(btn_row); br.setContentsMargins(0, 0, 0, 0)
    ok_btn  = QPushButton("OK")
    _ok_bg = theme.get("SUCCESS")
    ok_btn.setStyleSheet(
        f"background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; border:none; padding:4px 10px;")
    ok_btn.setFont(QFont("Arial", 11))
    cancel_btn = QPushButton("Cancel")
    cancel_btn.setStyleSheet(
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 10px;")
    cancel_btn.setFont(QFont("Arial", 11))
    ok_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    br.addWidget(ok_btn); br.addWidget(cancel_btn)
    lay.addWidget(btn_row)

    # Position near click, clamped to screen bounds
    from PySide6.QtWidgets import QApplication
    dlg.adjustSize()
    x = int(screen_pos.x())
    y = int(screen_pos.y())
    screen = QApplication.primaryScreen()
    if screen is not None:
        geom = screen.availableGeometry()
        dw, dh = dlg.width(), dlg.height()
        if x + dw > geom.right():
            x = geom.right() - dw
        if y + dh > geom.bottom():
            y = max(geom.top(), y - dh)  # flip above click point
        x = max(geom.left(), x)
        y = max(geom.top(), y)
    dlg.move(x, y)
    result = dlg.exec()
    if result != QDialog.DialogCode.Accepted:
        return None, None, None

    phase = combo.currentText()
    unc   = unc_spin.value() if unc_spin.value() > 0.0 else None
    fm    = (fm_cb.currentData() or None) if fm_cb is not None else None
    return phase, unc, fm


# ── Place a pick ──────────────────────────────────────────────────────────────

def _lane_owner_orid(sta: str, slot, pick_time: float, prefer=None):
    """
    Multi-event: resolve which origin owns a station lane (slot).
    Returns the owning orid, or None if indeterminate (no DB, <2 origins,
    unknown slot, no candidates).

    If `prefer` (usually the active ORID) is itself a valid candidate for
    the lane, it wins — this keeps single/two-event usage untouched.
    Ambiguity (several origins sharing one window) resolves to the closest
    origin at or before pick_time (arrivals follow their origin).
    """
    db = _st._db[0]
    if db is None or slot is None:
        return None
    o_times = _get_origin_times()
    if len(o_times) < 2:
        return None   # zero/one origin — nothing to resolve

    # wftag provenance (tagname='orid') is authoritative when present:
    # the waveform was recorded as cut FOR that origin — no inference.
    from .dsp import slot_id as _slot_id_fn
    _tr = next((t for t in _st.state.get("unique_traces", [])
                if _slot_id_fn(t) == slot), None)
    _wfid = getattr(_tr, '_wfid', None) if _tr is not None else None
    if _wfid:
        tagged = sorted(o for o in _get_wftag_map().get(int(_wfid), ())
                        if o in o_times)   # ignore tags of deleted origins
        if tagged:
            if prefer is not None and int(prefer) in tagged:
                return int(prefer)
            if len(tagged) > 1:
                before = [o for o in tagged if o_times[o] <= pick_time]
                pool = before or tagged
                tagged = [min(pool, key=lambda o: abs(pick_time - o_times[o]))]
            return int(tagged[0])

    _sta_slots, _ = _build_sta_slots()
    lane_map = _build_orid_lane_map(_sta_slots)
    _chan = next((s[4] for s in _sta_slots.get(sta, []) if s[1] == slot), None)
    # Origins the global map has already claimed to a DIFFERENT slot of this
    # station's same sensor/channel cannot also own this one (one origin —
    # one lane per station channel).
    claimed_elsewhere = {o for (s, c, o), (_li, sid) in lane_map.items()
                         if s == sta and c == _chan and sid != slot}
    # Multi-window station: the global origin→lane assignment is authoritative
    cands = sorted(o for (s, c, o), (_li, sid) in lane_map.items()
                   if s == sta and c == _chan and sid == slot)
    if not cands:
        # Single-window station (or origin not yet associated here):
        # candidates = origins whose time falls inside this trace's window —
        # minus origins that already own another lane here (cluster overlap)
        _win = next(((s[2], s[3]) for s in _sta_slots.get(sta, [])
                     if s[1] == slot), None)
        if _win is None:
            return None
        cands = sorted(o for o, t in o_times.items()
                       if _win[0] <= t <= _win[1]
                       and o not in claimed_elsewhere)
    if not cands:
        return None
    if prefer is not None and int(prefer) in cands:
        return int(prefer)   # preferred origin already owns this lane

    if len(cands) > 1:
        # Several origins share this window: take the closest origin time
        # at or before the pick (arrivals follow their origin)
        before = [o for o in cands if o_times[o] <= pick_time]
        pool = before or cands
        cands = [min(pool, key=lambda o: abs(pick_time - o_times[o]))]
    return int(cands[0])


def _maybe_switch_orid_for_lane(sta: str, slot, pick_time: float):
    """
    Multi-event: if the clicked lane belongs to a different origin than the
    active one, silently switch the active ORID — event bar highlight and
    origin state only, NO resort/rezoom — so the new pick auto-associates
    to (and renders on) the lane the user actually clicked.

    Conservative: never switches when the active ORID is a valid candidate
    for this lane (single-event and 1–2 event usage is untouched), and never
    switches on ambiguity.
    """
    db = _st._db[0]
    active = _st.state.get("orid")
    new_orid = _lane_owner_orid(sta, slot, pick_time, prefer=active)
    if new_orid is None or (active is not None and int(active) == new_orid):
        return

    orig = next((o for o in db.get_origins()
                 if int(o.get('orid', -1)) == new_orid), None)
    from .actions import set_event_quiet
    set_event_quiet(orid=new_orid)
    if orig is not None:
        set_event_quiet(lat=float(orig.get('lat', 0.0)),
                        lon=float(orig.get('lon', 0.0)),
                        time=float(orig.get('time', 0.0)))
        _dep = orig.get('depth')
        if _dep is not None and _dep != -999.0:
            set_event_quiet(depth=float(_dep))
    invalidate_assoc_map()

    # Event bar: move the highlight only
    bar = _st._event_bar[0]
    if bar is not None:
        rb = bar._cards.get(new_orid)
        if rb is not None:
            rb.setChecked(True)

    # Recolor existing pick labels for the new active origin
    refresh_picks()

    from .plot.canvas import set_status
    set_status(f"Pick on ORID:{new_orid} lane — switched active origin "
               f"(was ORID:{active})")
    print(f"  [PICK] silent ORID switch: {active} → {new_orid} "
          f"(lane owned by ORID:{new_orid})")


def effective_filter_desc(slot: int = None) -> str:
    """Human-readable description (≤30 chars, CSS detection.filter) of the
    filter in effect for *slot*: per-slot override else global viewer filter."""
    _filt = _st._slot_filter.get(slot) if slot is not None else None
    fmin = _filt[0] if _filt else _st.state.get("freqmin", 0.0)
    fmax = _filt[1] if _filt else _st.state.get("freqmax", 0.0)
    poles = _st.state.get("filter_poles", 4)
    tail = f" {poles}p " + ("ca" if _st.state.get("filter_causal") else "zp")
    if fmin > 0 and fmax > 0:
        return f"BP {fmin:g}-{fmax:g} Hz{tail}"
    if fmin > 0:
        return f"HP {fmin:g} Hz{tail}"
    if fmax > 0:
        return f"LP {fmax:g} Hz{tail}"
    return "unfiltered"


def _multi_loc_keys() -> set:
    """(sta, chan) pairs loaded (shown or hidden) under more than one
    location code — e.g. IU.COLA BHZ at '00' and '10'."""
    locs = {}
    for t in (list(_st.state.get("unique_traces", []))
              + list(_st.state.get("hidden_traces") or [])):
        locs.setdefault((t.stats.station, str(t.stats.channel or '').strip()),
                        set()).add((t.stats.location or '').strip())
    return {k for k, v in locs.items() if len(v) > 1}


def arrival_chan(tr, multi: set = None) -> str:
    """CSS arrival.chan for a lane.  The arrival table has no location
    column, so when the station has this channel under more than one
    location the code is packed in ('BHZ' + '00' → 'BHZ00') — the same
    rule as wfdisc (split back by wfdisc_source.split_chan_loc).  Plain
    channel otherwise.  *multi*: precomputed _multi_loc_keys() for loops."""
    chan = str(tr.stats.channel or '').strip()
    loc = (tr.stats.location or '').strip()
    if not loc:
        return chan
    if multi is None:
        multi = _multi_loc_keys()
    if (tr.stats.station, chan) not in multi:
        return chan
    from .datasources.wfdisc_source import pack_chan_loc
    return pack_chan_loc(chan, loc)


def _is_z(chan: str) -> bool:
    """Vertical component?  Works on location-packed arrival / wfdisc
    chans too ('BHZ00' → BHZ)."""
    from .datasources.wfdisc_source import split_chan_loc
    return split_chan_loc(str(chan or '').strip())[0].upper().endswith('Z')


def trace_matches_chan(tr, chan: str) -> bool:
    """Does lane *tr* carry arrival chan *chan*?  'BHZ00' → channel BHZ at
    location 00; a plain 'BHZ' matches BHZ at any location."""
    from .datasources.wfdisc_source import split_chan_loc
    base, loc = split_chan_loc((chan or '').strip())
    return (str(tr.stats.channel or '').strip() == base
            and (not loc or (tr.stats.location or '').strip() == loc))


def _place_pick(sta: str, chan: str, time_epoch: float,
                phase: str, uncertainty, lane_idx: int,
                slot: int = None, first_motion: str = None):
    """Create and display a pick; route to DB or session pool."""
    # A pick made in ORID N belongs to ORID N (Greg): the lane-owner guess
    # is only used when NO origin is active — it used to switch the active
    # origin (e.g. ORID 5 → 1 on a relocation sharing ORID 1's lane).
    if _st.state.get("orid") is None:
        try:
            _maybe_switch_orid_for_lane(sta, slot, time_epoch)
        except Exception as e:
            _dbg(1, f"picks._maybe_switch_orid_for_lane swallowed: {e}")
    _deltim = uncertainty if uncertainty is not None else -1.0
    # Arrival chan carries the location when the station has several
    # (IU.COLA.00 vs .10 → BHZ00 / BHZ10); raw chan kept for the triad fit
    _db_chan = chan
    _db_loc = None
    if slot is not None:
        from .dsp import slot_id as _sid_fn
        _tr = next((t for t in _st.state.get("unique_traces", [])
                    if _sid_fn(t) == slot), None)
        if _tr is not None:
            _db_chan = arrival_chan(_tr)
            _db_loc = _tr.stats.location or ''
    pick = {
        'sta':         sta,
        'chan':         _db_chan,
        'time':        time_epoch,
        'phase':       phase,
        'uncertainty': uncertainty,
        'deltim':      _deltim,
        'lane_idx':    lane_idx,
        'slot_id':     slot,   # which slot this pick belongs to
        'arid':        None,   # set if DB-backed
        'fm':          first_motion,   # FOCMEC character or None
    }

    # Array back-azimuth (measurement, not gate): picked station with
    # co-located elements loaded (hydro triad, mini-array) → TDOA delay
    # fit around the pick.  Stored on the arrival's CSS azimuth/slow
    # fields, which the locator's BAZ rows already consume; failure is
    # silent and never blocks the pick.
    _az = None
    try:
        from .analysis.triad import measure_pick_azimuth
        _az = measure_pick_azimuth(sta, chan, time_epoch, slot)
    except Exception as e:
        print(f"  [TRIAD] azimuth measurement failed: {e}")

    # Write pick to DB (always present — temp in-memory or project file)
    try:
        arid = _st._db[0].add_pick(
            sta        = sta,
            chan       = _db_chan,
            time_epoch = time_epoch,
            phase      = phase,
            uncertainty = uncertainty if uncertainty is not None else -1.0,
            azimuth    = _az['azimuth'] if _az else -1.0,
            delaz      = _az['delaz']   if _az else -1.0,
            slow       = _az['slow']    if _az else -1.0,
            delslo     = _az['delslo']  if _az else -1.0,
            filt       = effective_filter_desc(slot),
            state      = 'l',   # analyst pick
            loc        = _db_loc,
        )
        pick['arid'] = arid
        if first_motion:
            from .analysis.focmec import sense_to_fm
            _st._db[0].update_pick(arid, fm=sense_to_fm(first_motion))
        # Auto-associate to active origin if toggle is on
        if _st.state.get("auto_associate") and _st.state.get("orid") is not None:
            try:
                _st._db[0].associate(
                    arid=arid,
                    orid=_st.state["orid"],
                    phase=phase,
                    sta=sta,
                )
                invalidate_assoc_map()
                from .plot.canvas import set_status
                set_status(f"Phase {phase} associated to ORID:{_st.state['orid']}")
            except Exception as _ae:
                print(f"  auto-associate failed: {_ae}")
    except Exception as e:
        print(f"  DB pick write failed: {e}")
    if _az is not None:
        pick['azimuth'] = _az['azimuth']
        pick['slow']    = _az['slow']
        _v = _az['speed_kms']
        _v_s = f"  ·  {_v:.2f} km/s" if np.isfinite(_v) else ""
        print(f"  [TRIAD] {sta} {chan} [{_az['estimator']}]: "
              f"az={_az['azimuth']:.1f}°"
              f"±{_az['delaz']:.1f}  slow={_az['slow']:.3f} s/km"
              f"±{_az['delslo']:.3f}  snr={_az['snr']:.1f}  "
              f"band={_az['band'][0]:g}-{_az['band'][1]:g} Hz  "
              f"elems={','.join(_az['elems'])}")
        from .plot.canvas import set_status
        set_status(f"{sta} array azimuth {_az['azimuth']:.1f}°"
                   f" ± {_az['delaz']:.1f}°{_v_s}"
                   f"  ({_az['n_sta']} elements)")
    _draw_pick(pick)
    if pick.get('item') is None and not _st.state.get("picks_hidden"):
        # A freshly placed pick should always render — if it didn't, say why
        # (arrival row IS in the DB; only the marker is missing).
        _w = []
        _pick_geom(pick, why=_w)
        print(f"  [PICK] WARNING: {sta}.{chan} {phase} arid={pick['arid']} "
              f"saved to DB but NOT drawn: {'; '.join(_w) or 'unknown reason'}")
        try:
            from .plot.canvas import set_status
            set_status(f"Pick {phase} {sta} saved but not drawn — see console")
        except Exception:
            pass
    _st._db_picks.append(pick)

    _st.push_undo('add', pick)
    from .signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.arrivals_changed.emit()


_PICK_POLE_TOP =  0.45   # pole top  — near lane top edge
_PICK_POLE_BOT = -0.45   # pole bottom — near lane bottom edge


class _LanePickLine(pg.InfiniteLine):
    """
    InfiniteLine whose mouse interaction is confined to one lane's y-band.
    Co-temporal picks on different lanes (cluster events) overlap over the
    full canvas height — without this, pyqtgraph hands the drag to whichever
    line is on top, not the one in the lane the cursor is in. Declining
    hover/click outside the band lets the event fall through to the correct
    lane's line underneath.
    """

    def __init__(self, *args, lane_y0: float, lane_y1: float, **kwargs):
        super().__init__(*args, **kwargs)
        self._lane_y0 = lane_y0
        self._lane_y1 = lane_y1

    def _in_lane(self, ev) -> bool:
        try:
            vb = self.getViewBox()
            y = vb.mapSceneToView(ev.scenePos()).y()
            return self._lane_y0 <= y <= self._lane_y1
        except Exception:
            return True   # can't resolve position — don't block interaction

    def hoverEvent(self, ev):
        # hoverEvent is where InfiniteLine claims drags (ev.acceptDrags) —
        # decline outside the lane so the drag never starts here.
        if not ev.isExit() and not self._in_lane(ev):
            self.setMouseHover(False)
            return
        super().hoverEvent(ev)

    def mouseDragEvent(self, ev):
        if ev.isStart() and not self._in_lane(ev):
            ev.ignore()
            return
        super().mouseDragEvent(ev)

    def mouseClickEvent(self, ev):
        if not self._in_lane(ev):
            ev.ignore()
            return
        super().mouseClickEvent(ev)

# arid → set(orid) association map, shared by all picks. Built lazily from
# the assoc table; invalidated whenever associations change. Multi-origin
# aware: an arrival shared by several origins maps to all of them.
_ASSOC_MAP = [None]


_ORIGIN_TIMES = [None]


_WFTAG_MAP = [None]


def invalidate_assoc_map():
    """Force the arid→orids association map to rebuild on next draw."""
    _ASSOC_MAP[0] = None
    _ORIGIN_TIMES[0] = None
    _WFTAG_MAP[0] = None


def _get_wftag_map() -> dict:
    """Cached wfid → set(orid) from wftag rows (tagname='orid') — recorded
    provenance of which origin each waveform was cut/fetched for."""
    if _WFTAG_MAP[0] is None:
        m = {}
        try:
            for r in _st._db[0].get_wftags('orid'):
                m.setdefault(int(r['wfid']), set()).add(int(r['tagid']))
        except Exception as e:
            print(f"  wftag map build failed: {e}")
        _WFTAG_MAP[0] = m
    return _WFTAG_MAP[0]


def _get_origin_times() -> dict:
    """Cached orid → origin epoch time map (for assoc-aware lane matching)."""
    if _ORIGIN_TIMES[0] is None:
        m = {}
        try:
            for o in _st._db[0].get_origins():
                if o.get('orid') is not None and o.get('time') is not None:
                    m[int(o['orid'])] = float(o['time'])
        except Exception as e:
            print(f"  origin-time map build failed: {e}")
        _ORIGIN_TIMES[0] = m
    return _ORIGIN_TIMES[0]


def _get_assoc_map() -> dict:
    if _ASSOC_MAP[0] is None:
        m = {}
        try:
            for a in _st._db[0].get_all_assoc():
                m.setdefault(int(a.get('arid', -1)), set()).add(
                    int(a.get('orid', -1)))
        except Exception as e:
            print(f"  assoc map build failed: {e}")
        _ASSOC_MAP[0] = m
    return _ASSOC_MAP[0]


def _pick_geom(pick: dict, lane_by_slot=None, lane_by_sta=None, why=None):
    """Resolve a pick's lane + display geometry for the current scroll.

    Returns (t_display, pole_bot, pole_top) or None when the pick should
    not be rendered (orphan, off-window, outside trace bounds).  When the
    lane maps are given (refresh_picks builds them once per refresh) lane
    lookup is O(1); otherwise falls back to the linear trace scan for
    single-pick callers.  Sets pick['lane_idx'] as a side effect, exactly
    like the original inline logic."""
    from .dsp import slot_id as _slot_id
    t = pick['time']
    v = _st.state.get("scroll_pos", 0)
    traces = _st.state["unique_traces"]
    # Resolve the pick's lane from its slot_id (exact match) or fall back
    # to station name (first match — for DB-loaded picks without slot_id).
    lane = None
    _matched_tr = None
    _pick_slot = pick.get('slot_id')
    if _pick_slot is not None:
        if lane_by_slot is not None:
            hit = lane_by_slot.get(_pick_slot)
            if hit is not None:
                lane, _matched_tr = hit
        else:
            for i, tr in enumerate(traces):
                if _slot_id(tr) == _pick_slot:
                    lane, _matched_tr = i, tr
                    break
    if lane is None:
        if lane_by_sta is not None:
            hit = lane_by_sta.get(pick['sta'])
            if hit is not None:
                lane, _matched_tr = hit
        else:
            for i, tr in enumerate(traces):
                if tr.stats.station == pick['sta']:
                    lane, _matched_tr = i, tr
                    break
    if lane is None and _matched_tr is None:
        if why is not None:
            why.append(f"no loaded trace matches slot_id={_pick_slot} "
                       f"or sta={pick['sta']!r}")
        return None   # no matching trace loaded — orphan pick
    if lane is None:
        lane = pick.get('lane_idx', 0)
    else:
        pick['lane_idx'] = lane

    # Lanes beyond n_show have no trace drawn — don't render orphan picks
    if lane >= _st.state.get("n_show", 9999):
        if why is not None:
            why.append(f"lane {lane} >= n_show "
                       f"{_st.state.get('n_show')} (lane not displayed)")
        return None

    if _matched_tr is not None:
        # Don't render picks whose time falls outside the matched trace's
        # data window — bulletin arrivals for a different event time.
        _tr_t0 = float(_matched_tr.stats.starttime)
        _tr_t1 = float(_matched_tr.stats.endtime)
        _margin = 60.0   # allow 60s outside bounds for predicted arrivals
        if t < _tr_t0 - _margin or t > _tr_t1 + _margin:
            if why is not None:
                why.append(f"pick time {t:.1f} outside matched trace "
                           f"window {_tr_t0:.1f}-{_tr_t1:.1f} (±{_margin:g}s)")
            return None
        # Apply relative alignment shift if active
        _shift = getattr(_matched_tr, '_time_shift', 0.0)
        if _shift:
            t = t - _shift

    vis_idx = lane - v                    # absolute → visible-window index
    if not (0 <= vis_idx < _st.VISIBLE_LANES):
        if why is not None:
            why.append(f"lane {lane} outside scroll window "
                       f"(scroll_pos={v}, visible={_st.VISIBLE_LANES})")
        return None   # outside the current scroll window
    offset = -(vis_idx + 1)               # y-centre for this lane
    return t, offset + _PICK_POLE_BOT, offset + _PICK_POLE_TOP


def _pick_bg(pick: dict):
    """Label background from association status (engaged when an origin
    is loaded)."""
    _bg = _PICK_LABEL_BG
    _orid = _st.state.get("orid")
    if _orid is not None:
        arid = pick.get('arid')
        if arid is not None and _st._db[0] is not None:
            # Multi-origin aware: an arid may be associated to several orids
            _orids = _get_assoc_map().get(int(arid), set())
            if int(_orid) in _orids:
                _bg = _PICK_BG_ACTIVE_ORID
            elif _orids:
                _bg = _PICK_BG_OTHER_ORID
            else:
                _bg = _PICK_BG_UNASSOCIATED
    return _bg


def _draw_pick(pick: dict, lane_by_slot=None, lane_by_sta=None, geom=None):
    """
    Draw a floating pick marker: a short upward tick + a white box label
    that sits just above the trace.  No full-height InfiniteLine.
    """
    pw = _st.state.get("canvas")
    if pw is None:
        return
    if _st.state.get("picks_hidden"):
        return   # display-only hide toggle — picks still exist in _db_picks

    if geom is None:
        geom = _pick_geom(pick, lane_by_slot, lane_by_sta)
    if geom is None:
        pick['item'] = None
        pick['label'] = None
        return
    t, pole_bot, pole_top = geom

    # Full-lane flagpole
    tick = pg.PlotDataItem(
        x   = [t, t],
        y   = [pole_bot, pole_top],
        pen = pg.mkPen(theme.get("PICK_LINE"), width=2),
    )
    tick.setZValue(_PICK_Z)

    # Determine label background color based on association status.
    # Colors are only engaged when an origin is loaded (orid is set).
    _bg = _PICK_LABEL_BG
    _orid = _st.state.get("orid")
    if _orid is not None:
        arid = pick.get('arid')
        if arid is not None and _st._db[0] is not None:
            # Multi-origin aware: an arid may be associated to several orids
            _orids = _get_assoc_map().get(int(arid), set())
            if int(_orid) in _orids:
                _bg = _PICK_BG_ACTIVE_ORID
            elif _orids:
                _bg = _PICK_BG_OTHER_ORID
            else:
                _bg = _PICK_BG_UNASSOCIATED

    # Flag label — extends to the right from pole top
    label = pg.TextItem(
        text   = pick['phase'] + _fm_suffix(pick.get('fm')),
        color  = _PICK_LABEL_COLOR,
        fill   = _bg,
        anchor = (0.0, 0.5),    # left-centre → flag flies right from pole top
    )
    label.setFont(QFont("Courier", 11, QFont.Weight.Bold))
    label.setZValue(_PICK_Z + 1)
    label.setPos(t, pole_top)

    # Movable vertical line for drag interaction.
    # Only movable when pick mode is active (set by toggle_pick_mode).
    drag_line = _LanePickLine(
        pos      = t,
        angle    = 90,
        movable  = _st._pick_mode_active[0],
        pen      = pg.mkPen(None),
        hoverPen = pg.mkPen(theme.get("PICK_LINE"), width=3),
        lane_y0  = pole_bot,
        lane_y1  = pole_top,
    )
    drag_line.setZValue(_PICK_Z + 2)   # above flag so it catches mouse events
    drag_line.sigPositionChangeFinished.connect(
        _on_pick_moved_factory(pick)
    )

    pw.addItem(tick)
    pw.addItem(label)
    pw.addItem(drag_line)

    pick['item']      = tick
    pick['label']     = label
    pick['drag_line'] = drag_line

    # Uncertainty band: semi-transparent shaded region ±deltim
    deltim = pick.get('deltim', -1.0)
    if (deltim is not None and deltim > 0
            and _st.state.get("show_deltim", False)):
        # Draw thin edge lines at ±deltim boundaries
        _left = pg.PlotDataItem(
            x=[t - deltim, t - deltim],
            y=[pole_bot, pole_top],
            pen=pg.mkPen(theme.get("DELTIM_BAND_EDGE"), width=0.5),
        )
        _left.setZValue(_PICK_Z - 1)
        _right = pg.PlotDataItem(
            x=[t + deltim, t + deltim],
            y=[pole_bot, pole_top],
            pen=pg.mkPen(theme.get("DELTIM_BAND_EDGE"), width=0.5),
        )
        _right.setZValue(_PICK_Z - 1)
        pw.addItem(_left)
        pw.addItem(_right)
        pick['_unc_band'] = (_left, _right)
    else:
        pick['_unc_band'] = None


def _redraw_single_pick(pick: dict):
    """Remove and redraw a single pick — used for deferred color updates."""
    _remove_pick_items(pick)
    _draw_pick(pick)


def _reposition_pick(pick: dict, geom):
    """Move a pick's existing Qt items to new geometry instead of
    destroying and recreating them — the scroll fast path.  Falls back to
    a full redraw only when the deltim band needs to appear/disappear."""
    t, pole_bot, pole_top = geom

    # Deltim band presence must match what _draw_pick would produce; if it
    # flipped (W key, deltim edit) take the slow path once.
    deltim = pick.get('deltim', -1.0)
    want_band = bool(deltim is not None and deltim > 0
                     and _st.state.get("show_deltim", False))
    if want_band != bool(pick.get('_unc_band')):
        _remove_pick_items(pick)
        _draw_pick(pick, geom=geom)
        return

    tick = pick['item']
    tick.setData(x=[t, t], y=[pole_bot, pole_top])
    tick.setPen(pg.mkPen(theme.get("PICK_LINE"), width=2))

    label = pick['label']
    label.fill = pg.mkBrush(_pick_bg(pick))
    label.setColor(_PICK_LABEL_COLOR)
    label.setPos(t, pole_top)

    dl = pick['drag_line']
    dl._lane_y0 = pole_bot
    dl._lane_y1 = pole_top
    dl.setMovable(_st._pick_mode_active[0])
    dl.blockSignals(True)
    dl.setValue(t)
    dl.blockSignals(False)

    if want_band:
        _left, _right = pick['_unc_band']
        _left.setData(x=[t - deltim, t - deltim], y=[pole_bot, pole_top])
        _right.setData(x=[t + deltim, t + deltim], y=[pole_bot, pole_top])


def _remove_pick_items(pick: dict):
    """Remove a pick's GUI items from the canvas."""
    pw = _st.state.get("canvas")
    if pw is None:
        return
    for key in ('item', 'label', 'drag_line'):
        item = pick.get(key)
        if item is not None:
            try:
                pw.removeItem(item)
            except Exception as e:
                _dbg(1, f"picks._remove_pick_items swallowed: {e}")
    _band = pick.get('_unc_band')
    if _band is not None:
        items = _band if isinstance(_band, tuple) else (_band,)
        for item in items:
            try:
                pw.removeItem(item)
            except Exception as e:
                _dbg(1, f"picks._remove_pick_items swallowed: {e}")
    pick['item']      = None
    pick['label']     = None
    pick['drag_line'] = None
    pick['_unc_band'] = None

def _on_pick_moved_factory(pick: dict):
    """
    Return a closure connected to drag_line.sigPositionChangeFinished.
    Deferred via QTimer so the drag_line is fully released before we
    remove and recreate it.
    """
    def _handler(line):
        from PySide6.QtCore import QTimer
        new_time = round(line.value(), 3)
        # line.value() is DISPLAY coords — in relative/aligned mode traces
        # (and picks) are drawn shifted by tr._time_shift.  Add it back to
        # get epoch time, same as click placement does (see _shift above
        # in _handle_pick_click).  Without this the DB gets a small
        # axis coordinate stored as epoch → arrival lands in 1970.
        from .dsp import slot_id as _slot_id
        _shift = 0.0
        _pslot = pick.get('slot_id')
        for _tr in _st.state.get("unique_traces", []):
            if ((_pslot is not None and _slot_id(_tr) == _pslot) or
                    (_pslot is None and _tr.stats.station == pick['sta'])):
                _shift = getattr(_tr, '_time_shift', 0.0)
                break
        if _shift:
            new_time = round(new_time + _shift, 3)
        old_time = pick['time']
        if abs(new_time - old_time) < 0.001:
            return

        def _do_update():
            # Push undo entry before mutating
            _st.push_undo('move', {
                **{k: v for k, v in pick.items()
                   if k not in ('item', 'label', 'drag_line')},
                '_old_time': old_time,
                '_new_time': new_time,
            })

            pick['time'] = new_time

            # Persist to DB if backed
            db  = _st._db[0]
            arid = pick.get('arid')
            if db is not None and arid is not None:
                try:
                    db.update_arrival_time(arid, new_time)
                except Exception as e:
                    _dbg(1, f"picks._on_pick_moved: {e}")

            # Remove all GUI items and redraw at new position
            _remove_pick_items(pick)
            _draw_pick(pick)

            from .signals import _sigs_ref
            s = _sigs_ref()
            if s:
                s.arrivals_changed.emit()

            from .plot.canvas import set_status
            try:
                from obspy import UTCDateTime
                t_str = str(UTCDateTime(new_time))[:19]
            except Exception:
                t_str = f"{new_time:.3f}"
            set_status(f"Moved {pick['phase']}  {pick['sta']}  →  {t_str}")

        QTimer.singleShot(0, _do_update)

    return _handler

# ── Context menu (right-click) ────────────────────────────────────────────────

def _show_pick_context_menu(pick: dict, pool: list, screen_pos, pw):
    """Show right-click context menu for an existing pick."""
    menu = QMenu(pw.window())
    menu.setStyleSheet(
        f"QMenu {{ background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')}; "
        f"border:1px solid {theme.get('BORDER')}; }}"
        "QMenu::item { padding:4px 18px; }"
        f"QMenu::item:selected {{ background:{theme.get('ACCENT')}; }}"
        f"QMenu::item:disabled {{ color:{theme.get('MENU_ITEM_DISABLED')}; }}"
    )

    t_str  = str(UTCDateTime(pick['time']))[:19]
    header = menu.addAction(f"  {pick['phase']}  ·  {pick['sta']}  ·  {t_str}")
    header.setEnabled(False)
    header.setFont(QFont("Arial", 10, QFont.Weight.Bold))
    menu.addSeparator()

    edit_act   = menu.addAction("Edit phase / uncertainty…")
    adjust_act = menu.addAction("Adjust uncertainty (drag)…")
    delete_act = menu.addAction("Delete pick")

    # ── Amplitude measurement ─────────────────────────────────────────────
    menu.addSeparator()
    arid = pick.get('arid')
    amp_act = menu.addAction("Measure Amplitude…")
    amp_act.setEnabled(arid is not None)
    if arid is None:
        amp_act.setToolTip("Only available for DB-backed picks")

    # Association actions (only when DB + origins exist)
    timedef_act = timedef_orid = None
    assoc_targets = {}    # QAction -> target orid
    unassoc_targets = {}  # QAction -> target orid
    orid = _st.state.get('orid')
    # The shortcuts target the ACTIVE origin — the one the analyst is in
    # (other origins stay reachable through the submenus).  The lane-owner
    # guess is only a fallback when no origin is active.
    if orid is None:
        try:
            orid = _lane_owner_orid(pick.get('sta'), pick.get('slot_id'),
                                    pick.get('time'))
        except Exception as e:
            _dbg(1, f"picks._lane_owner_orid (menu) swallowed: {e}")
    if arid is not None and _st._db[0] is not None:
        try:
            origins = _st._db[0].get_origins()
        except Exception:
            origins = []
        my_orids = set()
        try:
            my_orids = _st._db[0].get_assoc_orids(arid)
        except Exception:
            pass
        if origins:
            menu.addSeparator()
        # Top-level shortcut for the lane-aware/active origin
        if orid is not None and origins:
            if orid in my_orids:
                a = menu.addAction(f"Unassociate from ORID:{orid}")
                unassoc_targets[a] = orid
                # time-defining flag (assoc.timedef) for that origin —
                # Locate opens with a non-defining time unchecked
                try:
                    _td = _st._db[0].get_timedef(arid, orid)
                except Exception:
                    _td = None
                timedef_act = menu.addAction(f"Time defining for ORID:{orid}")
                timedef_act.setCheckable(True)
                timedef_act.setChecked(_td != 'n')
                timedef_act.setToolTip(
                    "Unchecked = this pick's time is not used to locate\n"
                    "ORID:%s (assoc timedef 'n') — the Locate dialog opens\n"
                    "with its Time def box unchecked.  It stays associated."
                    % orid)
                timedef_orid = orid
            else:
                a = menu.addAction(f"Associate to ORID:{orid}")
                assoc_targets[a] = orid
        # All other origins via submenus
        others = [o for o in origins if o.get('orid') != orid]
        if others:
            sub_a = sub_u = None
            for o in others:
                oid = int(o['orid'])
                lbl = (f"ORID:{oid}   {o.get('lat', 0.0):.2f}°  "
                       f"{o.get('lon', 0.0):.2f}°")
                if oid in my_orids:
                    if sub_u is None:
                        sub_u = menu.addMenu("Unassociate from…")
                    unassoc_targets[sub_u.addAction(lbl)] = oid
                else:
                    if sub_a is None:
                        sub_a = menu.addMenu("Associate to…")
                    assoc_targets[sub_a.addAction(lbl)] = oid

    action = menu.exec_(screen_pos.toPoint()
                         if hasattr(screen_pos, 'toPoint') else screen_pos)

    if action is None:
        return
    if action == edit_act:
        _edit_pick_dialog(pick, pool, pw)
    elif action == adjust_act:
        _start_deltim_adjust(pick, pw)
    elif action == delete_act:
        _delete_pick(pick, pool)
    elif action == amp_act:
        try:
            from .dialogs.amplitude_dialog import amplitude_dialog
            amplitude_dialog(pick)
        except Exception as e:
            print(f"  amplitude_dialog failed: {e}")
    elif timedef_act is not None and action == timedef_act:
        on = timedef_act.isChecked()        # state AFTER the click
        try:
            _st._db[0].set_timedef(arid, timedef_orid, on)
            from .plot.canvas import set_status
            set_status(f"{pick.get('phase', '')} {pick.get('sta', '')}: time "
                       f"{'defining' if on else 'NOT defining'} for "
                       f"ORID:{timedef_orid}")
            from .signals import _sigs_ref
            s_ = _sigs_ref()
            if s_:
                s_.arrivals_changed.emit()
        except Exception as e:
            print(f"  set timedef failed: {e}")
    elif action in assoc_targets:
        t_orid = assoc_targets[action]
        try:
            _st._db[0].associate(
                arid=arid, orid=t_orid,
                phase=pick.get('phase', ''),
                sta=pick.get('sta', ''),
            )
            invalidate_assoc_map()
            _remove_pick_items(pick)
            from .plot.canvas import set_status
            set_status(f"Phase {pick.get('phase','')} associated to "
                       f"ORID:{t_orid}")
        except Exception as e:
            print(f"  associate failed: {e}")
    elif action in unassoc_targets:
        t_orid = unassoc_targets[action]
        try:
            _st._db[0].unassociate(arid, t_orid)
            invalidate_assoc_map()
            _remove_pick_items(pick)
            from .plot.canvas import set_status
            set_status(f"Phase {pick.get('phase','')} unassociated from "
                       f"ORID:{t_orid}")
        except Exception as e:
            print(f"  unassociate failed: {e}")

    if action in assoc_targets or action in unassoc_targets:
        from .plot.canvas import _refresh_picks
        from PySide6.QtCore import QTimer
        QTimer.singleShot(50, _refresh_picks)


def _start_deltim_adjust(pick: dict, pw):
    """Enter interactive deltim adjustment mode with draggable edge handles."""
    from .plot.canvas import set_status

    pick_time = pick['time']
    # Apply time shift for relative alignment
    _matched_tr = None
    from .dsp import slot_id as _sid2
    _ps = pick.get('slot_id')
    if _ps is not None:
        for tr in _st.state["unique_traces"]:
            if _sid2(tr) == _ps:
                _matched_tr = tr
                break
    _shift = getattr(_matched_tr, '_time_shift', 0.0) if _matched_tr else 0.0
    t_display = pick_time - _shift

    current_deltim = pick.get('deltim', -1.0)
    if current_deltim <= 0:
        current_deltim = 0.5  # start with 0.5s if unset


    # Resolve the pick's lane y-position for edge handles
    v = _st.state.get("scroll_pos", 0)
    _lane = pick.get('lane_idx', 0)
    _vis_idx = _lane - v
    _off = -(_vis_idx + 1)
    _pole_top = _off + _PICK_POLE_TOP
    _pole_bot = _off + _PICK_POLE_BOT

    # Create draggable edge handles as short PlotDataItems (lane-limited).
    # We overlay invisible movable InfiniteLines for drag interaction,
    # and visible PlotDataItems for the lane-clipped visual.
    _edge_c   = theme.get("DELTIM_ADJUST_EDGE")
    _edge_pen = pg.mkPen(_edge_c, width=2, style=Qt.PenStyle.DashLine)

    # Invisible movable lines for drag interaction
    left_edge = pg.InfiniteLine(
        pos=t_display - current_deltim, angle=90, movable=True,
        pen=pg.mkPen(None), hoverPen=pg.mkPen(_edge_c, width=3))
    left_edge.setZValue(_PICK_Z + 5)

    right_edge = pg.InfiniteLine(
        pos=t_display + current_deltim, angle=90, movable=True,
        pen=pg.mkPen(None), hoverPen=pg.mkPen(_edge_c, width=3))
    right_edge.setZValue(_PICK_Z + 5)

    # Visible lane-limited dashed lines
    left_vis = pg.PlotDataItem(
        x=[t_display - current_deltim, t_display - current_deltim],
        y=[_pole_bot, _pole_top], pen=_edge_pen)
    left_vis.setZValue(_PICK_Z + 4)
    right_vis = pg.PlotDataItem(
        x=[t_display + current_deltim, t_display + current_deltim],
        y=[_pole_bot, _pole_top], pen=_edge_pen)
    right_vis.setZValue(_PICK_Z + 4)

    pw.addItem(left_edge)
    pw.addItem(right_edge)
    pw.addItem(left_vis)
    pw.addItem(right_vis)

    _all_items = [left_edge, right_edge, left_vis, right_vis]
    _st.state.setdefault('_deltim_edges', []).extend(_all_items)

    _finished = [False]

    def _on_edge_moved(line):
        if _finished[0]:
            return
        new_deltim = abs(line.value() - t_display)
        new_deltim = max(0.01, round(new_deltim, 3))
        left_edge.blockSignals(True)
        right_edge.blockSignals(True)
        left_edge.setValue(t_display - new_deltim)
        right_edge.setValue(t_display + new_deltim)
        left_edge.blockSignals(False)
        right_edge.blockSignals(False)
        # Update visible lane-limited lines
        left_vis.setData(
            x=[t_display - new_deltim, t_display - new_deltim],
            y=[_pole_bot, _pole_top])
        right_vis.setData(
            x=[t_display + new_deltim, t_display + new_deltim],
            y=[_pole_bot, _pole_top])
        pick['deltim'] = new_deltim
        pick['uncertainty'] = new_deltim
        _remove_pick_items(pick)
        _draw_pick(pick)
        # Auto-accept after drag release
        from PySide6.QtCore import QTimer
        QTimer.singleShot(50, lambda: _finish(accept=True))

    left_edge.sigPositionChangeFinished.connect(_on_edge_moved)
    right_edge.sigPositionChangeFinished.connect(_on_edge_moved)

    set_status(f"Drag green edges to adjust uncertainty \u00b1{current_deltim:.3f} s")

    def _finish(accept=True):
        if _finished[0]:
            return
        _finished[0] = True
        for e in _all_items:
            try:
                pw.removeItem(e)
            except Exception:
                pass
            try:
                _st.state.get('_deltim_edges', []).remove(e)
            except ValueError:
                pass
        if accept:
            final_deltim = pick.get('deltim', -1.0)
            if pick.get('arid') is not None and _st._db[0] is not None:
                _st._db[0].update_pick(pick['arid'], deltim=final_deltim)
            set_status(f"Uncertainty set to \u00b1{final_deltim:.3f} s")


def _edit_pick_dialog(pick: dict, pool: list, pw):
    """Dialog to change phase label and uncertainty of an existing pick."""
    # Resolve channel code — fall back to the matched trace's channel
    # if the pick's own chan is missing or placeholder ('-').
    _chan = (pick.get('chan') or '').strip()
    if not _chan or _chan == '-':
        from .dsp import slot_id as _sid3
        _ps = pick.get('slot_id')
        if _ps is not None:
            for _tr in _st.state.get("unique_traces", []):
                if _sid3(_tr) == _ps:
                    _chan = _tr.stats.channel
                    pick['chan'] = _chan
                    break
    phases = _phase_list_for_channel(_chan)

    dlg = QDialog(pw.window())
    dlg.setWindowTitle("Edit Pick")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.resize(220, 180)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(6)

    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    combo = QComboBox()
    combo.setStyleSheet(
        f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}"
        f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; }}"
    )
    combo.setFont(QFont("Arial", 12))
    populate_phase_combo(combo, _chan)
    if pick['phase'] in phases:
        combo.setCurrentText(pick['phase'])
    lay.addWidget(QLabel("Phase:"))
    lay.addWidget(combo)

    unc_spin = QDoubleSpinBox()
    unc_spin.setRange(0.0, 60.0)
    unc_spin.setSingleStep(0.1)
    unc_spin.setDecimals(2)
    unc_spin.setSpecialValueText("none")
    unc_spin.setValue(pick.get('uncertainty') or 0.0)
    unc_spin.setStyleSheet(
        f"QDoubleSpinBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}")
    lay.addWidget(QLabel("Uncertainty (s):"))
    lay.addWidget(unc_spin)
    fm_cb = None
    if _phenom_for_channel(_chan) == 'seismic':
        lay.addWidget(QLabel("First motion:"))
        _has_h = station_has_horizontals(pick.get('sta'), pick.get('time'))
        fm_cb = _fm_combo(pick.get('fm'), phase=combo.currentText(), chan=_chan,
                          has_horizontals=_has_h)
        lay.addWidget(fm_cb)
        combo.currentTextChanged.connect(
            lambda ph: fill_fm_combo(fm_cb, fm_cb.currentData(), ph, _chan, _has_h))

    btn_row = QWidget(); btn_row.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    br = QHBoxLayout(btn_row); br.setContentsMargins(0, 0, 0, 0)
    ok_btn     = QPushButton("Apply")
    _ok_bg = theme.get("SUCCESS")
    ok_btn.setStyleSheet(
        f"background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; border:none; padding:4px 10px;")
    cancel_btn = QPushButton("Cancel")
    cancel_btn.setStyleSheet(
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 10px;")
    ok_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    br.addWidget(ok_btn); br.addWidget(cancel_btn)
    lay.addWidget(btn_row)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return

    new_phase = combo.currentText()
    new_unc   = unc_spin.value() if unc_spin.value() > 0.0 else None

    pick['phase']       = new_phase
    pick['uncertainty'] = new_unc
    pick['deltim']      = new_unc if new_unc is not None else -1.0
    if fm_cb is not None:
        pick['fm'] = fm_cb.currentData() or None

    # Update DB if backed
    if pick.get('arid') is not None and _st._db[0] is not None:
        from .analysis.focmec import sense_to_fm
        _fields = dict(iphase=new_phase,
                       deltim=new_unc if new_unc is not None else -1.0)
        if fm_cb is not None:
            _fields['fm'] = sense_to_fm(pick.get('fm'))
        _st._db[0].update_pick(pick['arid'], **_fields)

    # Redraw to update label text and uncertainty band
    _remove_pick_items(pick)
    _draw_pick(pick)


def _delete_pick(pick: dict, pool: list):
    """Remove a pick from canvas, pool, and DB if backed."""
    _remove_pick_items(pick)
    if pick in pool:
        pool.remove(pick)
    if pick.get('arid') is not None and _st._db[0] is not None:
        try:
            # Snapshot of the arrival + assoc/amplitude/detection rows, so
            # Ctrl+Z restores the pick exactly (same arid, associations,
            # amplitudes, first motion, lane)
            pick['_snapshot'] = _st._db[0].delete_pick(pick['arid'])
        except Exception as e:
            _dbg(1, f"picks._delete_pick swallowed: {e}")
    _st.push_undo('delete', pick)
    from .signals import _sigs_ref
    _s = _sigs_ref()
    if _s:
        _s.arrivals_changed.emit()


# ── Undo ──────────────────────────────────────────────────────────────────────

def undo_pick():
    """Ctrl+Z — reverse the last pick action."""
    entry = _st.pop_undo()
    if entry is None:
        from .plot.canvas import set_status
        set_status("Nothing to undo")
        return

    action = entry['action']
    pick   = entry['pick']

    if action == 'add':
        # Undo an add = delete it
        # Find the live pick object in pools
        for p in _st._db_picks:
            if p['time'] == pick['time'] and p['sta'] == pick['sta']:
                _delete_pick(p, _st._db_picks)
                return

    elif action == 'move':
        # Undo a move = snap back to old time
        old_time = pick.get('_old_time')
        if old_time is None:
            return
        # The entry is snapshotted BEFORE the move, so pick['time'] is the
        # OLD time — the live pick now sits at _new_time.  Match by arid
        # (survives load_db_picks rebuilding the pool), else sta + new time.
        _arid = pick.get('arid')
        _new_t = pick.get('_new_time', pick['time'])
        for p in _st._db_picks:
                if ((_arid is not None and p.get('arid') == _arid) or
                        (_arid is None and p['sta'] == pick['sta']
                         and abs(p['time'] - _new_t) < 0.01)):
                    # Update DB
                    db   = _st._db[0]
                    arid = p.get('arid')
                    if db is not None and arid is not None:
                        try:
                            db.update_arrival_time(arid, old_time)
                        except Exception as e:
                            _dbg(1, f"undo move: {e}")
                    p['time'] = old_time
                    # Update drag_line position
                    dl = p.get('drag_line')
                    if dl is not None:
                        try:
                            dl.setPos(old_time)
                        except Exception:
                            pass
                    _remove_pick_items(p)
                    _draw_pick(p)
                    from .signals import _sigs_ref
                    s = _sigs_ref()
                    if s:
                        s.arrivals_changed.emit()
                    from .plot.canvas import set_status
                    try:
                        from obspy import UTCDateTime
                        _ts = str(UTCDateTime(old_time))[:19]
                    except Exception:
                        _ts = f"{old_time:.3f}"
                    set_status(f"Undo move: {p.get('phase', '')}  "
                               f"{p['sta']}  →  {_ts}")
                    return
        print(f"  undo move: no live pick found for {pick.get('sta')} "
              f"arid={_arid}")

    elif action == 'delete':
        # Undo a delete = re-add it
        snap = pick.get('_snapshot')
        db = _st._db[0]
        if snap and db is not None:
            # Exact restore: original arrival row and its assoc, amplitude
            # and detection rows; the pick keeps its slot / first motion.
            try:
                arid = db.restore_pick(snap)
            except Exception as e:
                _dbg(1, f"picks.undo_pick restore failed: {e}")
                arid = None
            if arid is not None:
                pick_new = {k: v for k, v in pick.items()
                            if k not in ('item', 'label', 'drag_line',
                                         '_unc_band', '_snapshot')}
                pick_new['arid'] = arid
                # Lane from the slot (lanes may have moved since the delete)
                from .dsp import slot_id as _sid_fn
                sid = pick_new.get('slot_id')
                for i, tr in enumerate(_st.state.get("unique_traces", [])):
                    if sid is not None and _sid_fn(tr) == sid:
                        pick_new['lane_idx'] = i
                        break
                invalidate_assoc_map()
                _st._db_picks.append(pick_new)
                _draw_pick(pick_new)
                from .signals import _sigs_ref
                s = _sigs_ref()
                if s:
                    s.arrivals_changed.emit()
                from .plot.canvas import set_status
                set_status(f"Undo delete: {pick_new.get('sta')} "
                           f"{pick_new.get('phase')} restored (arid {arid})")
                return
        # No snapshot (session pick with no DB row): re-place as before
        lane_idx = pick.get('lane_idx', 0)
        pick_new = dict(pick)
        pick_new['item']  = None
        pick_new['label'] = None
        _place_pick(
            pick_new['sta'], pick_new['chan'], pick_new['time'],
            pick_new['phase'], pick_new['uncertainty'], lane_idx,
            slot=pick_new.get('slot_id'), first_motion=pick_new.get('fm'),
        )


# ── Load DB picks onto canvas ─────────────────────────────────────────────────

def sync_canvas_picks():
    """
    Differentially sync canvas pick markers with the DB arrival table:
      • remove markers whose arrival rows no longer exist (e.g. cascade
        deletes from the CSS Metadata dialog);
      • add markers for DB arrivals not yet on the canvas (e.g. a
        bulletin import onto already-loaded traces).
    Existing pool picks are never redrawn or re-matched, so inline
    slot/lane assignments made by _place_pick are untouched (a full
    load_db_picks() would wipe them on pure-duplicate traces).
    """
    if _st._db[0] is None:
        return
    invalidate_assoc_map()   # assoc rows may have changed with the arrivals
    try:
        rows = _st._db[0].get_all_picks()
    except Exception as e:
        _dbg(1, f"picks.sync_canvas_picks swallowed: {e}")
        return
    arids = {int(r['arid']) for r in rows if r.get('arid') is not None}
    gone = [p for p in _st._db_picks
            if p.get('arid') is not None and int(p['arid']) not in arids]
    for p in gone:
        _remove_pick_items(p)
        try:
            _st._db_picks.remove(p)
        except ValueError:
            pass
    # Add DB arrivals that aren't on the canvas yet
    pool_arids = {int(p['arid']) for p in _st._db_picks
                  if p.get('arid') is not None}
    new_rows = [r for r in rows
                if r.get('arid') is not None
                and int(r['arid']) not in pool_arids]
    if new_rows:
        _sta_slots, _sid_to_lane = _build_sta_slots()
        _orid_lanes = _build_orid_lane_map(_sta_slots)
        n_added = 0
        for row in new_rows:
            pick = _pick_from_row(row, _sta_slots, _sid_to_lane, {},
                                  _orid_lanes)
            if pick is None:
                continue   # station not loaded on canvas
            _draw_pick(pick)
            _st._db_picks.append(pick)
            n_added += 1
        if n_added:
            print(f"  sync_canvas_picks: {n_added} new pick(s) drawn")


def _build_sta_slots():
    """Lane-matching lookups for DB arrival rows:
    station → [(lane_idx, slot_id, t0, t1, chan), ...] and slot_id → lane.
    chan is the ARRIVAL chan — location packed in when the station has
    several (BHZ00 / BHZ10), so picks land on their own sensor's lanes."""
    from .dsp import slot_id as _slot_id
    _sta_slots = {}
    _sid_to_lane = {}
    _multi = _multi_loc_keys()
    for i, tr in enumerate(_st.state["unique_traces"]):
        sta = tr.stats.station
        sid = _slot_id(tr)
        _sta_slots.setdefault(sta, []).append(
            (i, sid, float(tr.stats.starttime), float(tr.stats.endtime),
             arrival_chan(tr, _multi)))
        _sid_to_lane[sid] = i
    return _sta_slots, _sid_to_lane


def _build_orid_lane_map(_sta_slots):
    """Global per-station origin → lane assignment for overlapping windows.

    In a multi-event cluster the trace windows of one station overlap, so
    an origin time can fall inside several windows and no per-pick rule
    can tell time-shifted copies of the same cut apart.  The one-to-one
    structure of the dataset resolves it: per station, origins claim lanes
    greedily in time order — each origin (time-cluster) takes the
    earliest-starting unused lane whose span contains its origin time.
    Done separately per arrival chan (channel + packed location), so a
    station with two sensors (IU.COLA.00 / .10) gives each origin one lane
    PER SENSOR instead of handing the second sensor's lane to the next
    origin.  Returns {(sta, chan, orid): (lane_idx, slot_id)}.
    """
    try:
        assoc_rows = _st._db[0].get_all_assoc()
    except Exception:
        return {}
    o_times = _get_origin_times()
    sta_orids = {}
    for a in assoc_rows:
        sta = (a.get('sta') or '').strip()
        orid = a.get('orid')
        if sta and orid is not None and int(orid) in o_times:
            sta_orids.setdefault(sta, set()).add(int(orid))

    out = {}
    for sta, orids in sta_orids.items():
        by_chan = {}
        for s in _sta_slots.get(sta, []):
            by_chan.setdefault(s[4], []).append(s)
        for chan, cslots in by_chan.items():
            slots = sorted(cslots, key=lambda s: s[2])
            if len(slots) < 2:
                continue   # single window — unambiguous, no map needed
            used = set()
            cur_t, cur_lane = None, None
            for o in sorted(orids, key=lambda o: o_times[o]):
                t_o = o_times[o]
                if cur_t is not None and abs(t_o - cur_t) <= 1e-3:
                    lane = cur_lane   # same event time (e.g. AutoPick copy)
                else:
                    lane = None
                    for s in slots:
                        if s[0] not in used and s[2] <= t_o <= s[3]:
                            lane = s
                            break
                    if lane is not None:
                        used.add(lane[0])
                    cur_t, cur_lane = t_o, lane
                if lane is not None:
                    out[(sta, chan, o)] = (lane[0], lane[1])
    return out


def _pick_from_row(row, _sta_slots, _sid_to_lane, _prov_map,
                   orid_lanes=None):
    """Build a canvas pick dict from a DB arrival row, matched to a
    lane/slot.  Returns None when the pick's station has no loaded trace.

    Matching priority:
      1. provenance mapping (handles pure duplicates) — but only when
         consistent with the pick's channel.  Projects saved before
         channel-aware matching pin picks to whatever lane they were on
         then (e.g. HHE); stale mappings must not win over chan.
      2. channel-aware matching:
           chan specified (e.g. HHZ) → only lanes with that exact chan;
           chan missing/'-'          → prefer Z-component lanes.
         Within candidates, time-overlap wins; when several overlapping
         windows contain the pick (multi-event, same station), the lane
         is resolved through the association (arid → orid → origin time →
         the window cut around that origin).  Falls back to the first
         candidate.
    """
    from .constants import DEBUG
    sta = row.get('sta', '').strip()
    slots = _sta_slots.get(sta)
    if not slots:
        return None

    pick_time = float(row.get('time', 0.0))
    arid = row.get('arid')
    row_chan = (row.get('chan') or '').strip()

    best_lane = None
    best_sid = None
    if arid is not None and arid in _prov_map:
        prov_sid = _prov_map[arid]
        prov_lane = _sid_to_lane.get(prov_sid)
        if prov_lane is not None:
            _ptr = _st.state["unique_traces"][prov_lane]
            prov_chan = arrival_chan(_ptr)
            if row_chan and row_chan != '-':
                # packed match (BHZ00), or a pre-packing bare chan on the
                # lane it was saved on
                _prov_ok = (prov_chan == row_chan
                            or str(_ptr.stats.channel or '').strip() == row_chan)
            else:
                # '-' picks belong on a Z lane when one exists
                _has_z = any(_is_z(s[4]) for s in slots)
                _prov_ok = (_is_z(prov_chan)
                            or not _has_z)
            if _prov_ok:
                best_lane = prov_lane
                best_sid = prov_sid
            elif DEBUG:
                print(f"  _pick_from_row: arid {arid} provenance lane "
                      f"{sta}.{prov_chan} inconsistent with chan "
                      f"'{row_chan or '-'}' — re-matching by channel")

    if best_lane is None:
        if row_chan and row_chan != '-':
            cand = [s for s in slots if s[4] == row_chan]
            if not cand:
                # Bare 'BHZ' (bulletin) on a station whose lanes are packed
                # (BHZ00 / BHZ10): any lane of that channel, not "any Z"
                _ut = _st.state["unique_traces"]
                cand = [s for s in slots
                        if s[0] < len(_ut) and trace_matches_chan(_ut[s[0]], row_chan)]
            if not cand:
                # Requested chan not loaded — prefer Z, then anything
                cand = ([s for s in slots if _is_z(s[4])]
                        or slots)
        else:
            cand = ([s for s in slots if _is_z(s[4])]
                    or slots)
        span = [s for s in cand if s[2] <= pick_time <= s[3]]
        if len(span) > 1 and arid is not None:
            # Overlapping windows (multi-event cluster, same station):
            # resolve the lane through the association — arid → orid →
            # that origin's globally assigned lane (each origin owns one
            # lane; see _build_orid_lane_map), not whichever neighbouring
            # trace happens to contain the pick time.
            resolved = False
            if orid_lanes:
                for o in sorted(_get_assoc_map().get(int(arid), ())):
                    own = [s for s in span
                           if orid_lanes.get((sta, s[4], o), (None,))[0] == s[0]]
                    if own:
                        span = own
                        resolved = True
                        break
            if not resolved:
                # Fallback (no assoc/orid map): the latest-starting window
                # containing the origin time — the tightest cut.
                o_times = _get_origin_times()
                t_os = [o_times[o]
                        for o in _get_assoc_map().get(int(arid), ())
                        if o in o_times]
                if t_os:
                    t_o = min(t_os)
                    own = [s for s in span if s[2] <= t_o <= s[3]]
                    if own:
                        span = [max(own, key=lambda s: s[2])]
        if span:
            best_lane, best_sid = span[0][0], span[0][1]
        else:
            best_lane, best_sid = cand[0][0], cand[0][1]

    _row_deltim = row.get('deltim', -1.0)
    return {
        'sta':        sta,
        'chan':        row.get('chan', ''),
        'time':       pick_time,
        'phase':      row.get('iphase', '?'),
        'uncertainty': _row_deltim if _row_deltim > 0 else None,
        'deltim':     _row_deltim if _row_deltim > 0 else -1.0,
        'lane_idx':   best_lane,
        'slot_id':    best_sid,
        'arid':       row.get('arid'),
        'fm':         _fm_sense(row.get('fm')),
    }


def load_db_picks():
    """
    Pull all arrivals from the DB and draw them on the canvas.
    Called after project open or metadata import.

    When multiple slots exist for the same station (different time windows),
    each pick is matched to the slot whose time range contains the pick time.
    Falls back to the first slot for that station if no time overlap is found.
    """
    if _st._db[0] is None:
        return
    invalidate_assoc_map()

    # Clear existing DB pick items
    for pick in list(_st._db_picks):
        _remove_pick_items(pick)
    _st._db_picks.clear()

    _sta_slots, _sid_to_lane = _build_sta_slots()
    _orid_lanes = _build_orid_lane_map(_sta_slots)

    # Provenance arid→slot mapping (set by apply_provenance on project restore)
    _prov_map = _st.state.pop("_prov_arid_to_slot", {})

    # Honor the hide-unassociated display toggle at load time too —
    # otherwise picks appear on project open and silently vanish on the
    # first zoom/scroll (refresh_picks honors it, this path didn't).
    unassoc_hidden = _st.state.get("unassoc_hidden", False)
    amap = _get_assoc_map() if unassoc_hidden else {}
    if unassoc_hidden and not amap:
        # No associations exist anywhere — hiding would blank every pick.
        unassoc_hidden = False

    rows = _st._db[0].get_all_picks()
    skipped = 0
    n_hidden = 0
    for row in rows:
        pick = _pick_from_row(row, _sta_slots, _sid_to_lane, _prov_map,
                              _orid_lanes)
        if pick is None:
            skipped += 1
            continue
        if unassoc_hidden:
            try:
                if not amap.get(int(pick.get('arid', -1)), set()):
                    _st._db_picks.append(pick)   # kept, just not drawn
                    n_hidden += 1
                    continue
            except Exception:
                pass
        _draw_pick(pick)
        _st._db_picks.append(pick)
    if skipped:
        print(f"  load_db_picks: {skipped} pick(s) skipped (station not loaded)")
    if n_hidden:
        print(f"  load_db_picks: {n_hidden} unassociated pick(s) not drawn "
              f"(hide-unassociated toggle is ON)")


def toggle_show_deltim():
    """Toggle display of pick uncertainty bands (W key)."""
    from .plot.canvas import set_status
    show = not _st.state.get("show_deltim", False)
    _st.state["show_deltim"] = show
    # Redraw all picks to add/remove bands
    refresh_picks()
    set_status(f"Uncertainty bands {'ON' if show else 'OFF'}")


# ── Refresh pick positions after scroll ──────────────────────────────────────

def refresh_picks():
    """
    Remove and redraw every pick for the current scroll position.
    Call this whenever scroll_pos changes so picks follow their traces.
    """
    # Rebuild theme-dependent pens/brushes unconditionally (cheap) so a theme
    # flip that lands before our bus handler runs still redraws correctly.
    _rebuild_pick_style()
    # Clean up any orphaned deltim edge handles
    pw = _st.state.get("canvas")
    for e in list(_st.state.get('_deltim_edges', [])):
        try:
            if pw:
                pw.removeItem(e)
        except Exception:
            pass
    _st.state['_deltim_edges'] = []

    if _st.state.get("picks_hidden"):
        for pick in _st._db_picks:
            _remove_pick_items(pick)
        return

    # Lane maps built once per refresh — O(1) lookup per pick instead of a
    # linear scan over all traces for every pick.
    from .dsp import slot_id as _slot_id
    lane_by_slot, lane_by_sta = {}, {}
    for i, tr in enumerate(_st.state.get("unique_traces", [])):
        lane_by_slot.setdefault(_slot_id(tr), (i, tr))
        lane_by_sta.setdefault(tr.stats.station, (i, tr))

    # Display-only filter: with unassoc_hidden set, picks not associated
    # to ANY origin are not drawn (big autopick runs leave
    # thousands of unassociated markers that cost scroll/zoom time).
    unassoc_hidden = _st.state.get("unassoc_hidden", False)
    amap = _get_assoc_map() if unassoc_hidden else {}
    if unassoc_hidden and not amap:
        # No associations exist anywhere (e.g. fresh DB, no origins yet) —
        # honoring the toggle would hide EVERY pick, which is never the
        # intent.  Show them until associations exist.
        unassoc_hidden = False

    for pick in _st._db_picks:
        if unassoc_hidden:
            try:
                if not amap.get(int(pick.get('arid', -1)), set()):
                    _remove_pick_items(pick)
                    continue
            except Exception:
                pass
        geom = _pick_geom(pick, lane_by_slot, lane_by_sta)
        if geom is None:
            _remove_pick_items(pick)
        elif pick.get('item') is None:
            _draw_pick(pick, geom=geom)
        else:
            _reposition_pick(pick, geom)


def toggle_picks_visible():
    """Display-only toggle: hide or show all pick markers.

    Picks are never removed from _db_picks — only their GUI items are
    added/removed, so the DB, pick table, and project save are unaffected.
    """
    hidden = not _st.state.get("picks_hidden", False)
    _st.state["picks_hidden"] = hidden
    if hidden:
        pw = _st.state.get("canvas")
        for e in list(_st.state.get('_deltim_edges', [])):
            try:
                if pw:
                    pw.removeItem(e)
            except Exception:
                pass
        _st.state['_deltim_edges'] = []
        for pick in _st._db_picks:
            _remove_pick_items(pick)
    else:
        refresh_picks()
    try:
        from .plot.canvas import set_status
        set_status(f"Picks {'hidden' if hidden else 'shown'} (display only)")
    except Exception:
        pass


def toggle_unassoc_visible():
    """Display-only toggle: hide or show picks not associated to ANY
    origin.  Associated picks (any orid, not just the active one) stay
    visible.  Nothing is removed from _db_picks or the DB."""
    hidden = not _st.state.get("unassoc_hidden", False)
    _st.state["unassoc_hidden"] = hidden
    refresh_picks()
    n_un = 0
    no_assocs = False
    if hidden:
        amap = _get_assoc_map()
        no_assocs = not amap
        n_un = sum(1 for p in _st._db_picks
                   if not amap.get(int(p.get('arid', -1)), set()))
    try:
        from .plot.canvas import set_status
        if hidden and no_assocs:
            set_status("Hide-unassociated is ON, but no associations exist "
                       "— all picks remain shown until origins are created")
        else:
            set_status(f"Unassociated picks "
                       f"{f'hidden ({n_un})' if hidden else 'shown'} "
                       f"(display only)")
    except Exception:
        pass


# ── Clear all picks from canvas ───────────────────────────────────────────────

def clear_picks():
    """Remove all pick GUI items from the canvas (called on clear_data)."""
    for pick in _st._db_picks:
        _remove_pick_items(pick)
    _st._db_picks.clear()
    _st._pick_undo_stack.clear()
