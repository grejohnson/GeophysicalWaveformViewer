# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
plot/canvas.py — Core waveform rendering pipeline.

Public API used by widgets and other modules:
  build_figure()            reset PlotWidget scene
  refresh_traces()          add/update visible PlotDataItems
  redraw()                  full refresh (build + cache + render)
  ensure_cached(traces)     spawn background filter/decimate worker
  set_status(msg)           update status bar label
  scroll_traces_up/down()   shift visible window by 1
  _visible_traces()         return current visible window
  _update_trace_scale(sta)  replot single trace after per-station scale change
"""
from gwv.constants import dbg as _dbg
import threading
import numpy as np
from concurrent.futures import ThreadPoolExecutor, as_completed
from PySide6.QtCore import Qt, QTimer
import pyqtgraph as pg

from .. import state as _st
from .. import theme
from .. import constants as _c
from ..dsp import (
    slot_id, _mk_cache_key, get_distance, get_dist_baz,
    get_max_pts, display_decimate,
    process_trace, _amp_unit,
)
from ..signals import _sigs_ref   # callable that returns current _sigs (avoids import order issues)


# ── Active color palette and pre-built pens ────────────────────────────────────
_PENS          = []
_ACTIVE_COLORS = list(theme.colors())   # mutable copy; swapped by set_colormap()


def init_canvas():
    """Call once after QApplication exists to pre-build QPen objects and timers."""
    global _PENS, _ACTIVE_COLORS
    _ACTIVE_COLORS = list(theme.colors())
    _PENS = [pg.mkPen(c, width=0.7) for c in _ACTIVE_COLORS]
    _xrange_timer.start   # reference to force attribute resolution
    _xrange_timer.timeout.connect(_apply_xrange)


_OVERRIDE_PENS = {}   # color → shared pen for temporary per-lane colors


def lane_color(sid, c_idx):
    """Color of lane *sid*: the temporary per-lane override (e.g. the
    Correlate dendrogram's family colors) when set, else the palette color
    for the station ordinal *c_idx*.  View ▸ Color clears the override."""
    ov = _st.state.get("_lane_color_override")
    if ov and sid in ov:
        return ov[sid]
    return _ACTIVE_COLORS[c_idx % len(_ACTIVE_COLORS)]


def set_lane_color_override(colors):
    """Temporarily color lanes {slot_id: color} (others keep the palette);
    None clears.  Persists until View ▸ Color (set_colormap) or a new call."""
    if colors:
        _st.state["_lane_color_override"] = dict(colors)
        for c in set(colors.values()):
            if c not in _OVERRIDE_PENS:
                _OVERRIDE_PENS[c] = pg.mkPen(c, width=0.7)
    else:
        _st.state.pop("_lane_color_override", None)
    _st.state["pens"] = {}       # force every line to re-pen on redraw


def _lane_pen(sid, c_idx, pens):
    """Shared (never freshly built) pen for lane *sid* — see _default_pen."""
    ov = _st.state.get("_lane_color_override")
    if ov and sid in ov and ov[sid] in _OVERRIDE_PENS:
        return _OVERRIDE_PENS[ov[sid]]
    return pens[c_idx % len(pens)]


def _default_pen(color):
    """Return the shared prebuilt default-width pen for `color`.

    Lines must be RESTORED with the same shared _PENS object they were
    created with: under the OpenGL viewport, setting a freshly-built pen of
    identical values after a thick-pen (selection) excursion leaves the
    curve rendering wider and fainter until the item is recreated.
    """
    try:
        idx = _ACTIVE_COLORS.index(color)
    except ValueError:
        idx = -1
    if _PENS and idx >= 0:
        return _PENS[idx % len(_PENS)]
    if color in _OVERRIDE_PENS:          # temporary family color
        return _OVERRIDE_PENS[color]
    return pg.mkPen(color, width=0.7)


def set_colormap(name: str, keep_override: bool = False):
    """Switch the active color palette and redraw all traces.  Choosing a
    palette (View ▸ Color) also drops any temporary per-lane colors."""
    global _PENS, _ACTIVE_COLORS
    if not keep_override:
        _st.state.pop("_lane_color_override", None)
    cmaps = theme.colormaps()
    colors = cmaps.get(name, cmaps["Default"])
    _ACTIVE_COLORS = list(colors)
    _PENS = [pg.mkPen(c, width=0.7) for c in _ACTIVE_COLORS]
    _st.state["colormap"] = name
    # Force a color refresh by clearing the stored pen colors so refresh_traces
    # picks up the new palette on the next redraw.
    _st.state["pens"] = {}
    redraw()
    _refresh_picks()   # predicts/cursor overlays use the contrast color


# On theme toggle: rebuild pens from the new theme's palettes and redraw.
theme.bus.changed.connect(
    lambda _n: set_colormap(_st.state.get("colormap", "Default"),
                            keep_override=True))


def contrast_color() -> str:
    """Return an overlay color that contrasts the active waveform palette
    (predicted-arrival ticks, pick-mode cursor) — theme- and palette-aware."""
    return theme.contrast_overlay(_st.state.get("colormap", "Default"))


# ── Debounce timers ───────────────────────────────────────────────────────────
_xrange_timer = QTimer()
_xrange_timer.setSingleShot(True)
_yrange_timer = QTimer()
_yrange_timer.setSingleShot(True)


# ── Status bar helper ─────────────────────────────────────────────────────────

def set_status(msg):
    from .. import state as _st2
    # Log every status message to gwv.log (append mode, one line per message)
    try:
        from datetime import datetime as _dt
        with open("gwv.log", "a") as _f:
            _f.write(f"{_dt.utcnow().isoformat()} {msg}\n")
    except Exception:
        pass
    # Show only the first line in the status bar
    line = msg.split('\n')[0][:200] if msg else ""
    lbl = _st2.state.get("_status_label")
    if lbl is not None:
        lbl.setText(line)


# ── Visible window ────────────────────────────────────────────────────────────

def _visible_traces():
    """Return only the VISIBLE_LANES traces in the current scroll window."""
    unique = _st.state["unique_traces"]
    pool   = unique[:_st.state["n_show"]]
    v      = _st.state.get("scroll_pos", 0)
    return pool[v : v + _st.VISIBLE_LANES]


_refsta_color_cache = {}   # (sta, int(epoch)) → refsta-or-sta


def _color_group_of(tr):
    """Grouping key for lane colors: REFSTA when the station belongs to an
    array (strict epoch-aware site lookup, same rules as FK/PSD), else STA.
    So all elements of an array share one color."""
    sta   = tr.stats.station
    key   = (sta, int(float(tr.stats.starttime)))
    if key in _refsta_color_cache:
        return _refsta_color_cache[key]
    grp = sta
    db_now = _st._db[0]
    if db_now is None:
        return grp   # don't cache — a DB may load later and bring refsta
    try:
        s_row = db_now.get_site(sta, float(tr.stats.starttime))
    except Exception:
        s_row = None
    if s_row is not None:
        r = (s_row.get('refsta') or '').strip()
        if r and r != '-':
            grp = r
    _refsta_color_cache[key] = grp
    return grp


def _sta_ordinals():
    """Palette index per lane over the full display order: the index
    advances whenever NET.STA (or NET.REFSTA for array elements) changes,
    so all channels of a station — and all elements of an array — share
    one color, and each new station gets the next palette color.  Indexed
    by absolute lane index (scroll_pos + i) — stable while scrolling.
    Single-color palettes (White) are unaffected — every ordinal maps to
    the same color."""
    pool = _st.state["unique_traces"][:_st.state["n_show"]]
    ords, run, prev = [], -1, None
    for tr in pool:
        key = (tr.stats.network, _color_group_of(tr))
        if key != prev:
            run += 1
            prev = key
        ords.append(run)
    return ords


# ── Scene setup ───────────────────────────────────────────────────────────────

def build_figure(preserve_scroll=False):
    global _last_refresh_key
    _last_refresh_key = None   # invalidate so next refresh_traces runs
    pw = _st.state["canvas"]
    if pw is None:
        return
    try:
        pw.getViewBox().sigXRangeChanged.disconnect(_on_xrange_changed)
    except (TypeError, RuntimeError):
        pass  # not connected — harmless on first call or double-disconnect
    try:
        pw.getViewBox().sigYRangeChanged.disconnect(_on_yrange_changed)
    except (TypeError, RuntimeError):
        pass

    # Snapshot the current view range BEFORE clearing — pw.clear() resets it.
    # Prefer _pending_xlim (set by sigXRangeChanged) as it's the most recent
    # user-visible range; fall back to pw.viewRange() which may be stale.
    _saved_xrange = _st._pending_xlim[0] or pw.viewRange()[0]
    if _c.DEBUG:
        print(f"  [BF] build_figure: saved_xrange={_saved_xrange}")

    pw.clear()
    _st.state["lines"]      = {}
    _st.state["offsets"]    = {}
    _st.state["pens"]       = {}
    _st.state["arrivals"]   = {}
    _st.state["separators"] = []
    _st.state["amp_scale_items"] = {}
    _st.state["_sel_regions"] = {}
    _st.state.pop("_last_tick_key", None)
    for p in _st._db_picks:
        p['item'] = None
        p['label'] = None

    # pw.clear() just removed any active cursor overlays from the scene, but
    # the state refs (and their toggle flags) still point at the live items —
    # re-add them so a filter change / rebuild doesn't silently kill the
    # dual cursor ('d'), ref line ('l') or crosshair ('c').
    for _ref in (_st._dual_region, _st._ref_line,
                 _st._crosshair_vline, _st._crosshair_hline,
                 _st._crosshair_label):
        if _ref[0] is not None:
            try:
                pw.addItem(_ref[0])
            except Exception as e:
                _dbg(1, f"build_figure cursor re-add swallowed: {e}")

    # Restore x-range exactly as it was before clear.
    # Only use the saved range if it looks like real epoch timestamps
    # (> 1e6), not pyqtgraph's default [0, 1].  In relative (t=0)
    # alignment every valid range is small seconds, so the epoch check
    # would discard the user's zoom on every rebuild — trust the saved
    # range there (relative mode implies traces are already loaded, so
    # the startup default-[0,1] race can't occur).
    _rel = _st.state.get("_align_mode") == "relative"
    if (_saved_xrange and (_rel or _saved_xrange[0] > 1e6)
            and _saved_xrange[1] - _saved_xrange[0] > 0.1):
        pw.setXRange(_saved_xrange[0], _saved_xrange[1], padding=0)
        if _c.DEBUG:
            print(f"  [BF] restored saved xrange: {_saved_xrange[0]:.3f}–{_saved_xrange[1]:.3f}")
    elif _st.state["xlim_global"]:
        pw.setXRange(*_st.state["xlim_global"], padding=0)
        if _c.DEBUG:
            print(f"  [BF] applied xlim_global: {_st.state['xlim_global']}")

    pw.setYRange(-(_st.VISIBLE_LANES + 0.5), -0.5, padding=0)
    pw.enableAutoRange('y', False)
    pw.enableAutoRange('x', False)

    pw.getViewBox().sigXRangeChanged.connect(_on_xrange_changed)
    pw.getViewBox().sigYRangeChanged.connect(_on_yrange_changed)
    _update_scrollbar_range()
    if _st._vscroll[0] is not None:
        if preserve_scroll:
            # Keep the analyst's place (e.g. filter change mid-review) —
            # restore scroll_pos, clamped to the rebuilt scrollbar range.
            sb = _st._vscroll[0]
            v  = min(_st.state.get("scroll_pos", 0), sb.maximum())
            _st.state["scroll_pos"] = v
            _st._sb_guard[0] = True
            sb.setValue(v)
            _st._sb_guard[0] = False
        else:
            # Reset state AND widget together — setValue(0) alone emits no
            # signal when the scrollbar is already at 0, leaving a stale
            # scroll_pos that diverges from the thumb position.  Callers
            # (sorts, aligns) redraw + refresh picks themselves.
            _st.state["scroll_pos"] = 0
            _st._sb_guard[0] = True
            _st._vscroll[0].setValue(0)
            _st._sb_guard[0] = False


# ── Display DC centering ──────────────────────────────────────────────────────

def dc_mean(cache_k):
    """Full-trace mean for display centering, cached per cache entry.

    Raw (unfiltered, no response removal) traces can carry a large DC offset;
    left in, A+/A− scaling amplifies it and marches the trace out of its lane,
    and autoscale peaks are inflated so the signal looks tiny.  Subtracting
    the full-trace mean at display time keeps every trace centered in its
    lane at any scale.  Display-only — cached physical values are untouched.
    Filtered traces have mean ≈ 0, so this is a no-op for them.
    """
    dc = _st.state.setdefault("_dc_means", {})
    m = dc.get(cache_k)
    if m is None:
        entry = _st.state["cache"].get(cache_k)
        m = float(np.mean(entry[1])) if entry is not None and len(entry[1]) else 0.0
        dc[cache_k] = m
    return m


_LANE_HALF = 0.48   # lanes are 1 unit tall; traces stay just inside the edges


def lane_y(cache_k, td, dd, scale, offset, xlim=None):
    """Display y of one lane's samples (td, dd).

    Centred on the mean of what is ON SCREEN when zoomed in (whole-trace
    mean otherwise) — a slow drift no longer pushes a zoomed-in trace off
    centre — then clipped just inside the lane, so Amp+ never draws over
    the neighbouring traces.  Display-only: cached values are untouched."""
    c = None
    if xlim is not None and len(td) and (td[0] < xlim[0] or td[-1] > xlim[1]):
        m = (td >= xlim[0]) & (td <= xlim[1])
        if m.any():
            c = float(np.mean(dd[m]))
    if c is None:
        c = dc_mean(cache_k)
    return np.clip((dd - c) * scale, -_LANE_HALF, _LANE_HALF) + offset


# ── X-range debounce ──────────────────────────────────────────────────────────

def _on_xrange_changed(viewbox, x_range):
    if _c.DEBUG:
        _old = _st._pending_xlim[0]
        if _old and abs(x_range[0] - _old[0]) > 0.5:
            print(f"  [XR] xrange CHANGED: {_old[0]:.3f}–{_old[1]:.3f} → "
                  f"{x_range[0]:.3f}–{x_range[1]:.3f}")
    _st._pending_xlim[0] = x_range
    _xrange_timer.start(100)


def _apply_xrange():
    xlim = _st._pending_xlim[0]
    if xlim is None:
        return
    if _in_refresh:
        # A refresh_traces() is in flight — retry shortly instead of silently
        # dropping the pass (dropping left stale coarse/clipped decimation on
        # screen after box zoom in/out until the user scrolled).
        _xrange_timer.start(50)
        return
    view_secs = xlim[1] - xlim[0]
    base      = get_max_pts()
    max_pts   = base * 2 if view_secs < 300 else base
    buf       = (xlim[1] - xlim[0]) * 0.25

    for sid, item in _st.state["lines"].items():
        cache_k = _mk_cache_key(sid)
        if cache_k not in _st.state["cache"] or item is None:
            continue
        t_full, d_full, t_dec, d_dec = _st.state["cache"][cache_k]
        if len(t_full) == 0:
            item.setData([], [])
            continue
        if t_full[0] >= xlim[0] - buf and t_full[-1] <= xlim[1] + buf:
            td, dd = t_dec, d_dec
        else:
            mask = (t_full >= xlim[0] - buf) & (t_full <= xlim[1] + buf)
            tv, dv = t_full[mask], d_full[mask]
            if len(tv) == 0:
                continue
            td, dd = display_decimate(tv, dv, max_pts)
        offset = _st.state["offsets"].get(sid, 0)
        scale = _st._trace_scales.get(sid, 1.0) * _st._trace_scale[0]
        item.setData(td, lane_y(cache_k, td, dd, scale, offset, xlim))

    _update_info_ruler()


# ── Y-range → lane snap (box zoom) ────────────────────────────────────────────
# Box zoom (RectMode / middle-drag) sets BOTH x and y ranges, but the lane
# machinery (VISIBLE_LANES, scroll_pos, picks, separators, scrollbar) never
# learned about the y change — the next refresh snapped y back and stomped the
# user's zoom.  Instead of fighting it, translate the zoomed y-range INTO the
# lane system: box-zooming into one lane becomes VISIBLE_LANES=1 with
# scroll_pos on that trace.  Zoom-undo / View All snaps lanes back out.

_in_ysnap = False   # guard: ignore sigYRangeChanged from our own setYRange


def _on_yrange_changed(viewbox, y_range):
    if _in_refresh or _in_ysnap:
        return                       # our own canonical setYRange calls
    _st._pending_ylim[0] = y_range
    _yrange_timer.start(150)


def _apply_ysnap():
    global _in_ysnap
    yr = _st._pending_ylim[0]
    if yr is None or _in_ysnap:
        return
    if _in_refresh:
        _yrange_timer.start(50)      # refresh in flight — retry, don't drop
        return
    _st._pending_ylim[0] = None
    y0, y1 = sorted(yr)
    old_vl = _st.VISIBLE_LANES
    # Already the canonical lane range?  Nothing to do.
    if abs(y0 - (-(old_vl + 0.5))) < 0.05 and abs(y1 - (-0.5)) < 0.05:
        return

    import math
    # Lane i (visible-window index) is centred at y = -(i+1).
    # Include lanes whose centres fall inside [y0, y1].  Indices may extend
    # beyond the current window (negative = above, >= old_vl = below) when
    # zooming OUT — they map onto neighbouring traces in the pool.
    first = math.ceil(-y1 - 1)
    last  = math.floor(-y0 - 1)
    if last < first:
        # Box missed every lane centre — use the lane under the box middle.
        first = last = int(-((y0 + y1) / 2.0 + 0.5))

    from ..constants import MAX_VISIBLE_LANES
    pool_n = min(len(_st.state.get("unique_traces", [])),
                 _st.state.get("n_show", 0) or 0)
    if pool_n < 1:
        return
    new_vl     = max(1, min(last - first + 1, MAX_VISIBLE_LANES, pool_n))
    new_scroll = _st.state.get("scroll_pos", 0) + first
    new_scroll = max(0, min(new_scroll, pool_n - new_vl))

    # Box confined to a single lane and shorter than the lane → amplitude
    # zoom: amplify that trace's per-trace scale so the boxed amplitude
    # range fills the lane.  Amp-ruler labels follow automatically
    # (±0.5/scale).  Recovery: zoom-out box, A−, or Normalize/Relative Amp.
    box_h = y1 - y0
    if first == last and 0.0 < box_h < 0.95:
        pool = _st.state["unique_traces"][:_st.state["n_show"]]
        if 0 <= new_scroll < len(pool):
            sid = slot_id(pool[new_scroll])
            _st._trace_scales[sid] = _st._trace_scales.get(sid, 1.0) / box_h
            _st._manual_scales[sid] = _st._manual_scales.get(sid, 1.0) / box_h
            if _c.DEBUG:
                print(f"  [YS] amp zoom: {sid}  box_h={box_h:.3f}  "
                      f"scale→{_st._trace_scales[sid]:.3g}")

    if _c.DEBUG:
        print(f"  [YS] lane snap: yr=({y0:.2f},{y1:.2f})  lanes {first}-{last}"
              f"  VL {old_vl}→{new_vl}  scroll→{new_scroll}")

    _in_ysnap = True
    try:
        _st.state["scroll_pos"] = new_scroll
        _st.VISIBLE_LANES = new_vl
        # Sync the visible-lanes combo without re-triggering _on_lanes_changed
        from ..app import _sync_lanes_combo
        _sync_lanes_combo(new_vl)
        _update_scrollbar_range()
        _sync_scrollbar()
        # Re-assert the canonical range directly — redraw() may dedup-skip
        # refresh_traces when scroll/VL happen to be unchanged.
        pw = _st.state.get("canvas")
        if pw:
            pw.setYRange(-(new_vl + 0.5), -0.5, padding=0)
        redraw()
        _refresh_picks()
    finally:
        _in_ysnap = False


def zoom_to_selected_extent():
    """Zoom the time axis to the selected trace(s)' full extent — 'Trace
    Extent' button / 'T' shortcut.  X-range only; lanes/y are untouched.
    Saves hunting a short trace with repeated box zooms when multi-day
    traces are loaded."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    sel = _st.state.get("selected_traces") or set()
    pool = _st.state.get("unique_traces", [])[:_st.state.get("n_show", 9999)]
    traces = [tr for tr in pool if slot_id(tr) in sel]
    if not traces:
        set_status("Trace Extent: select a trace first "
                   "(click its lane; Cmd/Ctrl-click for several).")
        return
    # Honor relative (t=0) alignment: _time_shift is subtracted from each
    # trace's plotted times, so subtract it here too or the range lands in
    # epoch coordinates while the view is in elapsed seconds.
    t0 = min(tr.stats.starttime.timestamp - getattr(tr, '_time_shift', 0.0)
             for tr in traces)
    t1 = max(tr.stats.endtime.timestamp - getattr(tr, '_time_shift', 0.0)
             for tr in traces)
    if _c.DEBUG:
        print(f"  [TE] trace extent: {len(traces)} trace(s)  "
              f"x=({t0:.1f},{t1:.1f})")
    pw.setXRange(t0, t1, padding=0)


# ── Trace rendering ───────────────────────────────────────────────────────────

_in_refresh = False    # guard against re-entrant calls from signal feedback
_last_refresh_key = None  # (n_cached, scroll_pos, pending_flags) — skip if unchanged

def refresh_traces():
    global _in_refresh, _last_refresh_key
    if _in_refresh:
        return
    # Skip redundant calls when nothing has changed since the last refresh
    n_cached = len(_st.state["cache"])
    scroll   = _st.state.get("scroll_pos", 0)
    pending  = bool(_st.state.get("_pending_scale_waveforms")
                     or _st.state.get("_pending_equalize_waveforms"))
    global_scale = _st._trace_scale[0]
    scales_hash = hash(tuple(sorted(_st._trace_scales.items())))
    cmap = _st.state.get("colormap", "Default")
    key = (n_cached, scroll, pending, global_scale, scales_hash, _st.VISIBLE_LANES, cmap)
    if key == _last_refresh_key:
        return
    _in_refresh = True
    try:
        _refresh_traces_inner()
        _last_refresh_key = key
    finally:
        _in_refresh = False
    # Keep the spectrogram panel in sync with filter/response/cache changes.
    # Cheap no-op unless the panel's inputs (cache key, region, settings)
    # actually changed — see spectrogram.refresh_if_stale().
    from .spectrogram import refresh_if_stale as _sgram_refresh_if_stale
    _sgram_refresh_if_stale()

def _refresh_traces_inner():
    pw     = _st.state["canvas"]
    traces = _visible_traces()
    n      = len(traces)
    if not pw or not n:
        return
    # Ensure autoRange stays off — pw.plot() can re-enable it internally
    pw.enableAutoRange('x', False)
    pw.enableAutoRange('y', False)
    # Adjust y-range to fit current VISIBLE_LANES (changes on Load Origin).
    # Traces live at y = -(i+1), so lane 0 is at -1, lane N-1 at -N.
    # Top edge at -0.5 sits just above lane 0; bottom at -(N+0.5) just below lane N-1.
    pw.setYRange(-(_st.VISIBLE_LANES + 0.5), -0.5, padding=0)
    if _c.DEBUG:
        _xr_before = pw.viewRange()[0]
        print(f"  [RT] refresh_traces entry: xrange={_xr_before[0]:.3f}–{_xr_before[1]:.3f}  "
              f"n_visible={n}  scroll_pos={_st.state.get('scroll_pos', 0)}")
    # Ensure any trace that became uncached (e.g. _on_inv_loaded cleared the
    # cache while the previous worker was still running) gets re-queued.
    # This is safe: ensure_cached returns immediately if processing is True
    # or if nothing is needed.
    # When a rescale is pending, scaling needs a peak for EVERY loaded trace
    # — but peaks are memoized per (slot, settings) in _st._trace_peaks, so
    # only process traces whose peak is actually unknown (e.g. the 3 slots
    # whose per-slot filter just changed), never the whole dataset when
    # memos still cover it.  On initial load no memos exist yet, so this
    # still caches everything in one worker (avoids the one-at-a-time
    # worker spawn pattern).
    if (_st.state.get("_pending_scale_waveforms")
            or _st.state.get("_pending_equalize_waveforms")):
        from .cursors import _peaks_missing_traces
        need = _peaks_missing_traces()
        ensure_cached(need if need else traces)
    else:
        ensure_cached(traces)

    # While a rescale is pending, recompute provisional scales from whatever
    # is cached so far — drawn traces are always correctly proportioned and
    # never fall back to the raw 1.0 scale (which flashed huge traces).
    if (_st.state.get("_pending_scale_waveforms")
            or _st.state.get("_pending_equalize_waveforms")):
        from .cursors import _recompute_scales_from_cache
        eq = bool(_st.state.get("_pending_equalize_waveforms"))
        if _recompute_scales_from_cache(equalize=eq):
            # All traces cached — scales are final; clear the pending flags.
            _st.state.pop("_pending_scale_waveforms", None)
            _st.state.pop("_pending_equalize_waveforms", None)

    shown = {slot_id(tr) for tr in traces}
    for sid in list(_st.state["lines"].keys()):
        if sid not in shown:
            item = _st.state["lines"].pop(sid)
            if item is not None:
                pw.removeItem(item)
            _st.state["offsets"].pop(sid, None)
            _st.state["pens"].pop(sid, None)
            arr = _st.state["arrivals"].pop(sid, None)
            if arr is not None:
                pw.removeItem(arr)

    xlim = pw.viewRange()[0]
    v    = _st.state.get("scroll_pos", 0)
    ords = _sta_ordinals()

    for i, tr in enumerate(traces):
        sid     = slot_id(tr)
        offset  = -(i + 1)
        abs_idx = v + i
        c_idx   = ords[abs_idx] if abs_idx < len(ords) else abs_idx
        color   = lane_color(sid, c_idx)
        _st.state["offsets"][sid] = offset

        cache_k = _mk_cache_key(tr)
        if cache_k not in _st.state["cache"]:
            if sid not in _st.state["lines"]:
                pens = _PENS if _PENS else [pg.mkPen(c, width=0.7) for c in _ACTIVE_COLORS]
                _st.state["lines"][sid]  = pw.plot([], [], pen=_lane_pen(sid, c_idx, pens))
                _st.state["pens"][sid]   = color
            continue

        t_full, d_full, t_dec, d_dec = _st.state["cache"][cache_k]

        def _blank():
            # nothing to draw in this lane: clear the trace's OLD curve —
            # left in place it showed at its previous lane after a scroll
            it_ = _st.state["lines"].get(sid)
            if it_ is not None:
                it_.setData([], [])

        if len(t_full) == 0:            # empty trace (e.g. a few-sample
            _blank()                    # segment that processed to nothing)
            continue
        if xlim and xlim[0] != xlim[1]:
            buf = (xlim[1] - xlim[0]) * 0.25
            if t_full[0] >= xlim[0] - buf and t_full[-1] <= xlim[1] + buf:
                td, dd = t_dec, d_dec
            else:
                mask = (t_full >= xlim[0] - buf) & (t_full <= xlim[1] + buf)
                tv, dv = t_full[mask], d_full[mask]
                if len(tv) == 0:
                    _blank()
                    continue
                td, dd = display_decimate(tv, dv, get_max_pts())
        else:
            td, dd = t_dec, d_dec

        if len(td) == 0:
            _blank()
            continue
        scale  = _st._trace_scales.get(sid, 1.0) * _st._trace_scale[0]
        yd     = lane_y(cache_k, td, dd, scale, offset, xlim)

        pens = _PENS if _PENS else [pg.mkPen(c, width=0.7) for c in _ACTIVE_COLORS]
        _sel_pen = (pg.mkPen(color, width=1.8)
                    if sid in _st.state["selected_traces"]
                    else _lane_pen(sid, c_idx, pens))
        if sid in _st.state["lines"] and _st.state["lines"][sid] is not None:
            if _st.state["pens"].get(sid) != color:
                _st.state["lines"][sid].setPen(_sel_pen)
                _st.state["pens"][sid] = color
            _st.state["lines"][sid].setData(td, yd)
        else:
            _st.state["lines"][sid] = pw.plot(td, yd, pen=_sel_pen)
            _st.state["pens"][sid]  = color

    # Re-assert Y range after plotting — pw.plot() can re-enable autoRange
    # internally via addItem(), which shifts lane boundaries and breaks
    # click-to-lane mapping.
    pw.enableAutoRange('y', False)
    pw.setYRange(-(_st.VISIBLE_LANES + 0.5), -0.5, padding=0)

    for sep in _st.state["separators"]:
        pw.removeItem(sep)
    _st.state["separators"] = []
    _sep_pen = pg.mkPen(theme.get("LANE_SEPARATOR"), width=1.0)
    for i in range(n + 1):
        sep = pg.InfiniteLine(pos=-(i + 0.5), angle=0,
                              pen=_sep_pen, movable=False)
        sep.setAcceptHoverEvents(False)
        sep.setZValue(10)
        pw.addItem(sep)
        _st.state["separators"].append(sep)

    tick_key = (
        tuple((tr.stats.station, tr.stats.channel) for tr in traces),
        _st.state["event_lat"],
        _st.state["event_lon"],
    )
    if tick_key != _st.state.get("_last_tick_key"):
        pw.getAxis('left').setTicks([[]])
        _st.state["_last_tick_key"] = tick_key

    # Re-sync selection highlight (lane offsets may have shifted on scroll)
    if _st.state["selected_traces"] or _st.state.get("_sel_regions"):
        _refresh_selection_pens()

    _update_info_ruler()
    _update_scrollbar_range()
    # If any visible traces are still uncached (e.g. user scrolled while a
    # worker was running), kick off a new worker now that the previous one
    # has finished and we're back on the GUI thread.
    ensure_cached(traces)
    n_total   = len(_st.state["unique_traces"])
    _resp_label = (_st.state.get("resp_output_display") or _st.state.get("resp_output", ""))
    resp_info = (f"  ·  Resp removed ({_resp_label})"
                 if _st.state.get("remove_response") and _st._inventory[0] is not None else "")
    if _c.DEBUG:
        _xr_after = pw.viewRange()[0]
        print(f"  [RT] refresh_traces exit:  xrange={_xr_after[0]:.3f}–{_xr_after[1]:.3f}")
    from ..dsp import filter_label
    set_status(f"{n_total} Traces Loaded  ·  "
               f"{filter_label(_st.state['freqmin'], _st.state['freqmax'])}"
               f"{resp_info}")


# ── Trace selection (click lanes; 'x' deletes from view) ──────────────────────

def _refresh_selection_pens():
    """Re-style every drawn lane: selected traces get a thicker pen and a
    tinted lane background."""
    pw  = _st.state.get("canvas")
    sel = _st.state["selected_traces"]
    for sid, item in _st.state["lines"].items():
        if item is None:
            continue
        color = _st.state["pens"].get(sid)
        if not color:
            continue
        if sid in sel:
            item.setPen(pg.mkPen(color, width=1.8))
        else:
            # Restore the EXACT shared pen object the line was created with.
            # Under the app's OpenGL viewport, restoring a fresh mkPen of
            # equal values after a thick-pen excursion leaves the curve
            # rendering wider/fainter ("lighter") until the item is
            # recreated — restoring the shared _PENS object renders
            # pixel-identical to an untouched line (verified empirically).
            item.setPen(_default_pen(color))

    # Lane background tint — one full-width rect per selected visible lane
    from PySide6.QtWidgets import QGraphicsRectItem
    from PySide6.QtGui import QPen as _QPen
    regions = _st.state.setdefault("_sel_regions", {})
    offsets = _st.state["offsets"]
    for sid in list(regions.keys()):
        if sid not in sel or sid not in offsets:
            reg = regions.pop(sid)
            if pw:
                pw.removeItem(reg)
    if pw:
        for sid in sel:
            off = offsets.get(sid)
            if off is None:
                continue
            # Tint extent: prefer the CACHED time array the trace is actually
            # drawn from (t_full already carries any _time_shift) — using
            # stats.starttime/endtime can drift from the drawn data and shift
            # the tint sideways.  Fall back to stats only while uncached.
            _tr_t0, _tr_t1 = 0.0, 1.0
            _stats_t0 = _stats_t1 = None
            for _tr in _st.state.get("unique_traces", []):
                if slot_id(_tr) == sid:
                    _stats_t0 = float(_tr.stats.starttime)
                    _stats_t1 = float(_tr.stats.endtime)
                    _shift = getattr(_tr, '_time_shift', 0.0)
                    if _shift:
                        _stats_t0 -= _shift
                        _stats_t1 -= _shift
                    _entry = _st.state["cache"].get(_mk_cache_key(_tr))
                    if _entry is not None and len(_entry[0]):
                        _tr_t0 = float(_entry[0][0])
                        _tr_t1 = float(_entry[0][-1])
                    else:
                        _tr_t0, _tr_t1 = _stats_t0, _stats_t1
                    break
            if _c.DEBUG and _stats_t0 is not None and (
                    abs(_tr_t0 - _stats_t0) > 1.0 or abs(_tr_t1 - _stats_t1) > 1.0):
                print(f"  [SEL-TINT] slot {sid}: cached t extent "
                      f"({_tr_t0:.1f},{_tr_t1:.1f}) differs from stats "
                      f"({_stats_t0:.1f},{_stats_t1:.1f}) by "
                      f"({_tr_t0-_stats_t0:+.1f},{_tr_t1-_stats_t1:+.1f}) s")
            # LOCAL geometry + setPos, never raw epoch coords in the rect:
            # the OpenGL paint engine quantizes item geometry to float32,
            # and at epoch magnitude (~1.8e9 s) that grid is 128 s — the
            # tint rendered shifted ~2-3 min right of the trace.  Local
            # coords near the origin survive; the epoch goes into the item
            # transform (same reason pg.InfiniteLine renders correctly).
            if sid in regions:
                regions[sid].setRect(0.0, -0.5, _tr_t1 - _tr_t0, 1.0)
                regions[sid].setPos(_tr_t0, off)
            else:
                reg = QGraphicsRectItem(0.0, -0.5, _tr_t1 - _tr_t0, 1.0)
                reg.setBrush(pg.mkBrush(*theme.rgba("REGION_SELECT")))
                reg.setPen(_QPen(Qt.PenStyle.NoPen))
                reg.setZValue(-5)
                reg.setAcceptHoverEvents(False)
                reg.setPos(_tr_t0, off)
                pw.addItem(reg, ignoreBounds=True)
                regions[sid] = reg


def _selection_status():
    n = len(_st.state["selected_traces"])
    if n:
        set_status(f"{n} trace(s) selected — Ctrl+click/drag adds, "
                   f"'x' deletes from view, Esc clears.")


def set_trace_selection(stas):
    """Replace the canvas trace selection with `stas` (iterable of station codes)."""
    sel = _st.state["selected_traces"]
    sel.clear()
    sel.update(stas)
    _refresh_selection_pens()
    _selection_status()


def toggle_trace_selection(sta):
    """Ctrl+click: toggle one station in/out of the selection."""
    sel = _st.state["selected_traces"]
    if sta in sel:
        sel.discard(sta)
    else:
        sel.add(sta)
    _refresh_selection_pens()
    _selection_status()


def clear_trace_selection():
    if _st.state["selected_traces"]:
        _st.state["selected_traces"].clear()
        _st._sel_anchor[0] = None
        _refresh_selection_pens()
        set_status("Trace selection cleared.")


def range_select_to(target_sid):
    """Shift+click: select all traces between the anchor and target_sid."""
    pool = _st.state["unique_traces"][:_st.state["n_show"]]
    anchor = _st._sel_anchor[0]
    if anchor is None or not pool:
        set_trace_selection({target_sid})
        _st._sel_anchor[0] = target_sid
        return
    # Find indices of anchor and target in the full pool
    idx_a = idx_t = None
    for i, tr in enumerate(pool):
        sid = slot_id(tr)
        if sid == anchor:
            idx_a = i
        if sid == target_sid:
            idx_t = i
    if idx_a is None:
        idx_a = 0
    if idx_t is None:
        return
    lo, hi = sorted((idx_a, idx_t))
    sids = {slot_id(pool[i]) for i in range(lo, hi + 1)}
    set_trace_selection(sids)


def shift_select_up():
    """Shift+Up: extend selection one lane upward."""
    _shift_select_arrow(-1)


def shift_select_down():
    """Shift+Down: extend selection one lane downward."""
    _shift_select_arrow(+1)


def _shift_select_arrow(direction):
    """Extend selection one lane in the given direction (+1 = down, -1 = up)."""
    pool = _st.state["unique_traces"][:_st.state["n_show"]]
    sel = _st.state["selected_traces"]
    if not pool:
        return
    if not sel:
        # Nothing selected — select the first visible trace
        v = _st.state.get("scroll_pos", 0)
        if v < len(pool):
            sid = slot_id(pool[v])
            set_trace_selection({sid})
            _st._sel_anchor[0] = sid
        return
    # Find the current extent of selection in the pool
    sel_indices = [i for i, tr in enumerate(pool) if slot_id(tr) in sel]
    if not sel_indices:
        return
    anchor = _st._sel_anchor[0]
    anchor_idx = None
    for i, tr in enumerate(pool):
        if slot_id(tr) == anchor:
            anchor_idx = i
            break
    if anchor_idx is None:
        anchor_idx = sel_indices[0]
    # Determine the moving edge (the end opposite the anchor)
    if direction < 0:
        edge = min(sel_indices)
        new_edge = max(0, edge - 1)
    else:
        edge = max(sel_indices)
        new_edge = min(len(pool) - 1, edge + 1)
    lo, hi = sorted((anchor_idx, new_edge))
    sids = {slot_id(pool[i]) for i in range(lo, hi + 1)}
    set_trace_selection(sids)


def delete_selected_traces():
    """Remove selected traces from the viewer.

    With a project open they are only HIDDEN: moved to hidden_traces, where
    no tool or export sees them, but project save still writes their wfdisc
    rows and provenance (visible=False), so they stay in the project and
    stay hidden on reopen.  Data ▸ Show Hidden Traces… brings them back;
    the Metadata dialog's wfdisc Delete is the only permanent delete.

    Without a project the traces are dropped from the session."""
    sel = set(_st.state["selected_traces"])   # set of slot_ids (int)
    if not sel:
        set_status("No traces selected — click a lane (Ctrl+click/drag for multiple).")
        return
    keep    = [tr for tr in _st.state["unique_traces"]
               if slot_id(tr) not in sel]
    deleted = [tr for tr in _st.state["unique_traces"]
               if slot_id(tr) in sel]
    hide = _st._project[0] is not None
    if not keep:
        set_status(f"Refusing to {'hide' if hide else 'delete'} every trace — "
                   f"leave at least one.")
        return
    _st.state["unique_traces"] = keep
    _st.state["cache"] = {k: v for k, v in _st.state["cache"].items()
                          if k[0] not in sel}
    if hide:
        _st.state.setdefault("hidden_traces", []).extend(deleted)
        if _c.DEBUG:
            print(f"  [HIDE] hid {[tr.id for tr in deleted]} — "
                  f"{len(_st.state['hidden_traces'])} hidden total")
    else:
        # Prune resp_stas only if NO remaining slot uses that station
        # (must come from the pre-pruned list — filtering the already-replaced
        # unique_traces found nothing, so pruning silently never happened)
        rs = _st.state.get("resp_stas")
        if rs:
            remaining_stas = {tr.stats.station for tr in keep}
            deleted_stas = {tr.stats.station for tr in deleted} - remaining_stas
            rs.difference_update(deleted_stas)
    for sid in sel:
        if not hide:   # hidden slots keep their scale for provenance
            _st._trace_scales.pop(sid, None)
            _st._manual_scales.pop(sid, None)
        _st._trace_peaks.pop(sid, None)
    _st.state["selected_traces"].clear()
    # Re-apply whichever scaling mode was last active
    if _st.state.get("_last_scale_mode") == "equalize":
        _st.state["_pending_equalize_waveforms"] = True
    else:
        _st.state["_pending_scale_waveforms"] = True
    # Clamp scroll so the view doesn't point past the shortened list
    v = _st.state.get("scroll_pos", 0)
    _st.state["scroll_pos"] = max(0, min(v, len(keep) - 1))
    redraw()
    _refresh_picks()   # remaining lanes shifted up — reposition pick markers
    _s = _sigs_ref()
    if _s:
        _s.wfdisc_changed.emit()
        _s.traces_changed.emit("append")   # carries load_mode; "append" = list
                                           # changed in place, not a fresh load
    if hide:
        set_status(f"Hid {len(sel)} trace(s) — still in the project; "
                   f"Data ▸ Show Hidden Traces… brings them back.")
    else:
        set_status(f"Removed {len(sel)} trace(s) from view.")


def copy_selected_trace():
    """Duplicate the single selected trace into a new lane below it (Shift+C).

    The copy gets its own slot_id, so it can carry an independent per-trace
    filter — select the copy and Apply a filter to compare bands side by side.
    Copies are view-only: not saved with the project as extra wfdisc rows
    (same source file), and 'x' deletes them like any lane.
    """
    sel = _st.state["selected_traces"]
    if len(sel) != 1:
        set_status("Copy needs exactly one selected trace "
                   "(click a lane to select it).")
        return
    sid = next(iter(sel))
    unique = _st.state["unique_traces"]
    idx = next((i for i, tr in enumerate(unique) if slot_id(tr) == sid), None)
    if idx is None:
        set_status("Selected trace not found.")
        return
    src = unique[idx]

    dup = src.copy()                       # deepcopy — re-stamp the slot_id
    new_sid = _st._next_slot_id[0]
    _st._next_slot_id[0] += 1
    dup._slot_id = new_sid
    unique.insert(idx + 1, dup)

    # Grow n_show if it was limiting (e.g. restored projects save the exact
    # trace count) — otherwise _visible_traces() pools unique[:n_show] and
    # the new lane draws as blank space.
    n_show = _st.state.get("n_show", 9999)
    if len(unique) > n_show:
        _st.state["n_show"] = n_show + 1
        if _st.n_show_entry[0] is not None:
            _st.n_show_entry[0].setText(str(n_show + 1))

    # Raw-counts snapshot so processing starts from unmodified data
    _raw = _st._raw_trace_data.get(sid)
    if _raw is not None:
        _st._raw_trace_data[new_sid] = _raw.copy()
    else:
        _st._raw_trace_data[new_sid] = dup.data.copy()
    # Inherit the source's per-trace filter override, if any
    if sid in _st._slot_filter:
        _st._slot_filter[new_sid] = _st._slot_filter[sid]

    # Select the copy so a filter Apply lands on it immediately
    _st.state["selected_traces"] = {new_sid}

    # Re-apply whichever scaling mode was last active (new lane needs a scale)
    if _st.state.get("_last_scale_mode") == "equalize":
        _st.state["_pending_equalize_waveforms"] = True
    else:
        _st.state["_pending_scale_waveforms"] = True
    redraw()
    _refresh_picks()   # lanes below the insertion shifted down — reposition
    _s = _sigs_ref()
    if _s:
        _s.wfdisc_changed.emit()
        _s.traces_changed.emit("append")
    set_status(f"Copied {src.stats.station}.{src.stats.channel} to a new "
               f"lane — copy is selected; set a filter and Apply to compare.")


def unhide_traces(traces):
    """Move *traces* from hidden_traces back into the viewer.  Each goes in
    at its distance-sorted place (others keep their order) when an origin
    is set, else at the end."""
    hidden = _st.state.get("hidden_traces") or []
    ids = {id(tr) for tr in traces}
    back = [tr for tr in hidden if id(tr) in ids]
    if not back:
        return
    _st.state["hidden_traces"] = [tr for tr in hidden if id(tr) not in ids]
    unique = _st.state["unique_traces"]
    have_origin = _st.state.get("event_lat") is not None
    for tr in back:
        sid = slot_id(tr)
        if (sid not in _st._raw_trace_data and sid not in _st._sac_file_map
                and hasattr(tr.data, '__len__') and len(tr.data) > 0):
            _st._raw_trace_data[sid] = tr.data.copy()
        if have_origin:
            key = (get_distance(tr), tr.stats.station)
            i = next((i for i, t in enumerate(unique)
                      if (get_distance(t), t.stats.station) > key), len(unique))
            unique.insert(i, tr)
        else:
            unique.append(tr)
    # Grow n_show if it was limiting (restored projects save the exact count)
    n_show = _st.state.get("n_show", 9999)
    if len(unique) > n_show:
        _st.state["n_show"] = len(unique)
        if _st.n_show_entry[0] is not None:
            _st.n_show_entry[0].setText(str(len(unique)))
    if _c.DEBUG:
        print(f"  [HIDE] unhid {[tr.id for tr in back]} — "
              f"{len(_st.state['hidden_traces'])} still hidden")
    if _st.state.get("_last_scale_mode") == "equalize":
        _st.state["_pending_equalize_waveforms"] = True
    else:
        _st.state["_pending_scale_waveforms"] = True
    redraw()
    _refresh_picks()
    _s = _sigs_ref()
    if _s:
        _s.wfdisc_changed.emit()
        _s.traces_changed.emit("append")
    set_status(f"Showing {len(back)} hidden trace(s) again"
               + (f" — {len(_st.state['hidden_traces'])} still hidden."
                  if _st.state['hidden_traces'] else "."))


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
    item.setData(td, lane_y(cache_k, td, dd, scale, offset, xlim))


# ── Hi-res capture support ────────────────────────────────────────────────────

def boost_capture_resolution(factor):
    """Temporarily re-supply visible curves at *factor*x decimation budget.

    Screen curves hold a get_max_pts()-sized min/max envelope; a hi-res
    capture rendered from that polyline looks jagged when zoomed.  This
    re-decimates the cached full-resolution data for the visible x-range
    with a factor-times-larger point budget and pushes it onto the curve
    items.  Returns a list of (item, x, y) originals — pass it to
    restore_capture_resolution() (in a finally block) to undo.
    """
    saved = []
    pw = _st.state.get("canvas")
    if not pw:
        return saved
    xlim = pw.viewRange()[0]
    if not xlim or xlim[0] == xlim[1]:
        return saved
    buf = (xlim[1] - xlim[0]) * 0.05
    max_pts = get_max_pts() * int(factor)
    for sid, item in _st.state["lines"].items():
        if item is None:
            continue
        cache_k = _mk_cache_key(sid)
        if cache_k not in _st.state["cache"]:
            continue
        t_full, d_full, _td, _dd = _st.state["cache"][cache_k]
        mask = (t_full >= xlim[0] - buf) & (t_full <= xlim[1] + buf)
        tv, dv = t_full[mask], d_full[mask]
        if len(tv) == 0:
            continue
        td, dd = display_decimate(tv, dv, max_pts)
        offset = _st.state["offsets"].get(sid, 0)
        scale = _st._trace_scales.get(sid, 1.0) * _st._trace_scale[0]
        saved.append((item, item.xData, item.yData))
        item.setData(td, lane_y(cache_k, td, dd, scale, offset, xlim))
    _dbg(1, f"canvas.boost_capture_resolution: {len(saved)} curves at "
            f"{max_pts} pts budget ({factor}x)")
    return saved


def restore_capture_resolution(saved):
    """Undo boost_capture_resolution() — restore original decimated data."""
    for item, x, y in saved:
        try:
            item.setData(x, y)
        except Exception as e:
            _dbg(1, f"canvas.restore_capture_resolution swallowed: {e}")


# ── Info ruler ────────────────────────────────────────────────────────────────

def _update_info_ruler():
    """Refresh the combined station-info + amplitude-scale ruler panel."""
    ruler = _st.state.get("_info_ruler")
    if ruler is None:
        return
    traces = _visible_traces()
    v      = _st.state.get("scroll_pos", 0)
    rows   = []
    ords   = _sta_ordinals()
    for idx, tr in enumerate(traces):
        sta      = tr.stats.station
        net      = tr.stats.network
        loc      = tr.stats.location or ""
        net_sta  = f"{net}.{sta}" if net else sta
        if loc and loc.strip() and loc.strip() != "--":
            net_sta += f".{loc.strip()}"
        net_sta += f".{tr.stats.channel}"
        dist_km, baz = get_dist_baz(tr)
        dist_baz = f"{dist_km:.0f} km {baz:.0f}°" if baz is not None else ""
        abs_idx  = v + idx
        c_idx    = ords[abs_idx] if abs_idx < len(ords) else abs_idx
        color    = lane_color(slot_id(tr), c_idx)

        # Show the physical amplitude that corresponds to the lane boundary at
        # the current display scale: lane spans ±0.5 in data coords, so the
        # physical value at the boundary is ±0.5/scale.  Updates immediately
        # when switching Proportional ↔ Equalize since scale is per-station.
        sid = slot_id(tr)
        scale = _st._trace_scales.get(sid, 1.0) * _st._trace_scale[0]
        if scale > 0:
            dmax =  0.5 / scale
            dmin = -0.5 / scale
        else:
            dmax, dmin = 1.0, -1.0

        unit = _amp_unit() if _st._resp_peaks.get(sid) is not None else ""
        # Effective filter for this lane: per-slot override, else global
        flt = _st._slot_filter.get(
            sid, (_st.state.get("freqmin", 0), _st.state.get("freqmax", 0)))
        # Lanes whose Nyquist can't support the corners are drawn raw
        # (process_trace skips them) — don't label a filter that wasn't
        # applied.
        _nyq = tr.stats.sampling_rate / 2.0
        if (flt[1] if flt[1] > 0 else flt[0]) >= _nyq:
            flt = (0, 0)
        rows.append((dmin, dmax, unit, net_sta, dist_baz, color, flt))
    ruler.update_lanes(rows)


# ── Cache worker ──────────────────────────────────────────────────────────────

def ensure_cached(traces):
    needed = [tr for tr in traces if _mk_cache_key(tr) not in _st.state["cache"]]
    if not needed:
        return
    # Don't pile up workers — one at a time.  refresh_traces() calls us again
    # after the current worker finishes and emits sigs.refresh.
    if _st.state.get("processing"):
        if _c.DEBUG:
            print(f"  [EC] blocked (processing=True) needed={[tr.stats.station for tr in needed]}")
        return

    if _c.DEBUG:
        import traceback as _tb
        _caller = _tb.format_stack(limit=4)[-2].strip().replace('\n', ' ')
        print(f"\n  [EC] spawning worker  needed={[tr.stats.station for tr in needed]}"
              f"  caller: {_caller}"
              f"  resp_peaks={dict(_st._resp_peaks)}")

    if len(_st.state["cache"]) > 300:
        prune = list(_st.state["cache"].keys())[:75]
        for k in prune:
            del _st.state["cache"][k]

    _st.state["processing"] = True

    def worker():
        freqmin     = _st.state["freqmin"]
        freqmax     = _st.state["freqmax"]
        remove_resp      = _st.state.get("remove_response", False)
        resp_stas_snap   = _st.state.get("resp_stas")   # per-station set snapshot
        resp_out         = _st.state.get("resp_output", "VEL")
        n                = len(needed)
        completed        = [0]

        # ── Batch-read source files ──────────────────────────────────────────
        # Group traces by source file so each file is read at most once,
        # even when many traces share the same file (e.g. MSEED cache).
        from collections import defaultdict
        from obspy import read as _obspy_read
        file_groups = defaultdict(list)
        for tr in needed:
            sid = slot_id(tr)
            fpath = _st._sac_file_map.get(sid)
            if fpath:
                file_groups[fpath].append(tr)

        for fpath, trs in file_groups.items():
            try:
                full_st = _obspy_read(fpath)
                # Same identity rule as the load-time scan, so a glued
                # BHE00 in the file matches the lane's BHE / loc 00
                from ..datasources.wfdisc_source import canonicalize_trace_id
                for _ftr in full_st:
                    canonicalize_trace_id(_ftr)
                for tr in trs:
                    # Match the full trace identity, not just the station —
                    # a multi-trace file (e.g. 3C MiniSEED) would otherwise
                    # hand every same-station slot the FIRST trace's samples.
                    sel = full_st.select(network=tr.stats.network,
                                         station=tr.stats.station,
                                         location=tr.stats.location,
                                         channel=tr.stats.channel)
                    # Fallbacks for files whose headers lack net/loc codes —
                    # but never another sensor: a candidate with a DIFFERENT
                    # non-blank location code is a different instrument
                    # (IU.COLA.00 vs .10).  Taking it put loc-10 samples
                    # under loc-00's 20-sps header (lane stretched ×2).
                    _loc = (tr.stats.location or '').strip()
                    def _same_sensor(c):
                        _cl = (c.stats.location or '').strip()
                        return not _loc or not _cl or _cl == _loc
                    if not sel:
                        sel = [c for c in full_st.select(station=tr.stats.station,
                                                         channel=tr.stats.channel)
                               if _same_sensor(c)]
                    if not sel:
                        # Last resort (odd channel naming) — but never a
                        # different component: the orientation letter must
                        # match, or a 3C file would hand every lane one trace
                        _o = str(tr.stats.channel or '')[-1:].upper()
                        sel = [c for c in full_st.select(station=tr.stats.station)
                               if _same_sensor(c)
                               and str(c.stats.channel or '')[-1:].upper() == _o]
                    # Samples are only valid under the lane's own header rate
                    _sr = float(tr.stats.sampling_rate)
                    _bad_sr = [c for c in sel
                               if abs(float(c.stats.sampling_rate) - _sr) > 1e-6 * _sr]
                    sel = [c for c in sel if c not in _bad_sr]
                    if sel:
                        # Same id in multiple epochs — take the closest starttime
                        best = min(sel, key=lambda c: abs(
                            float(c.stats.starttime) - float(tr.stats.starttime)))
                        tr.data = best.data.copy()
                        _st._raw_trace_data[slot_id(tr)] = tr.data.copy()
                    else:
                        print(f"  Full read: no matching data for {tr.id} "
                              f"({_sr:g} sps) in {fpath}"
                              + (f" — rejected {[(c.id, c.stats.sampling_rate) for c in _bad_sr]} "
                                 f"(sample rate differs)" if _bad_sr else "")
                              + " — lane left empty, not filled from another sensor")
            except Exception as e:
                print(f"  Full read failed {fpath}: {e}")
            finally:
                for tr in trs:
                    _st._sac_file_map.pop(slot_id(tr), None)

        # ── Process / filter / decimate each trace ───────────────────────────
        def _process_one(tr):
            sid = slot_id(tr)
            sta = tr.stats.station
            # Per-slot filter override; fall back to global
            _filt = _st._slot_filter.get(sid)
            _fmin = _filt[0] if _filt else freqmin
            _fmax = _filt[1] if _filt else freqmax
            # Compute per-station effective remove_resp — must match _mk_cache_key
            _sta_resp = remove_resp and (
                resp_stas_snap is None or sta in resp_stas_snap
            )
            skey = (_fmin, _fmax, _sta_resp, resp_out,
                    _st.state.get("infra_sensitivity_only", True),
                    _st.state.get("filter_poles", 4),
                    _st.state.get("filter_causal", False))
            try:
                t, d    = process_trace(tr, _fmin, _fmax)
                t_dec, d_dec = display_decimate(t, d, get_max_pts())
                return (sid, skey, t, d, t_dec, d_dec, None)
            except Exception as e:
                # Fallback: return raw data so the slot is cached and
                # doesn't trigger an infinite reprocessing loop.
                try:
                    t = tr.times("timestamp").astype(np.float64)
                    d = tr.data.astype(np.float32)
                    t_dec, d_dec = display_decimate(t, d, get_max_pts())
                    return (sid, skey, t, d, t_dec, d_dec, str(e))
                except Exception:
                    return (sid, skey, None, None, None, None, str(e))

        n_total = len(_st.state["unique_traces"])
        fmin    = _st.state.get("freqmin", 0)
        fmax    = _st.state.get("freqmax", 0)
        # Number already cached before this batch starts (computed once, not per-trace)
        n_before = len({k[0] for k in _st.state["cache"]})

        # Scale workers: response removal is CPU-heavy (FFT deconvolution),
        # plain bandpass is lighter.  Use more workers for filter-only jobs
        # to cut wall-clock time on machines with spare cores.
        import os
        _ncpu = os.cpu_count() or 2
        if remove_resp:
            max_w = 2
        else:
            max_w = min(_ncpu, n, 8)
        with ThreadPoolExecutor(max_workers=max_w) as ex:
            futs = [ex.submit(_process_one, tr) for tr in needed]
            for fut in as_completed(futs):
                sid, skey, t, d, t_dec, d_dec, err = fut.result()
                completed[0] += 1
                if err:
                    print(f"  Error slot {sid}: {err}")
                if skey is not None and t is not None:
                    cache_k = (sid,) + skey
                    _st.state["cache"][cache_k] = (t, d, t_dec, d_dec)
                    # Fresh data — drop any stale display-centering mean
                    _st.state.setdefault("_dc_means", {}).pop(cache_k, None)
                    if _c.DEBUG:
                        print(f"  [EC] cached slot {sid}")
                sigs = _sigs_ref()
                if sigs is not None:
                    try:
                        sigs.status.emit(
                            f"Rendering waveforms  ·  "
                            f"{n_before + completed[0]} / {n_total} traces"
                        )
                    except RuntimeError as e:
                        _dbg(1, f"plot.canvas.worker swallowed: {e}")
                    # Throttle refresh: emit every 5 traces or on the last one
                    # to avoid flooding the GUI thread with redundant redraws.
                    if completed[0] % 5 == 0 or completed[0] == n:
                        try:
                            sigs.refresh.emit()
                        except RuntimeError as e:
                            _dbg(1, f"plot.canvas.worker swallowed: {e}")

        _st.state["processing"] = False
        if _c.DEBUG:
            print(f"  [EC] worker DONE  processing=False  cached_keys={[k[0] for k in _st.state['cache']]}")
        n_done = n_before + completed[0]
        sigs2 = _sigs_ref()
        if sigs2 is not None:
            try:
                if n_done >= n_total:
                    sigs2.status.emit(
                        f"Ready  ·  {n_total} traces  ·  {fmin:.3g}–{fmax:.3g} Hz"
                    )
                else:
                    sigs2.status.emit(
                        f"Rendering waveforms  ·  {n_done} / {n_total} traces"
                        f"  ·  scroll to load remaining"
                    )
            except RuntimeError as e:
                _dbg(1, f"plot.canvas.worker swallowed: {e}")
            try:
                sigs2.refresh.emit()
            except RuntimeError as e:
                _dbg(1, f"plot.canvas.worker swallowed: {e}")

    threading.Thread(target=worker, daemon=True).start()


# ── Sort helpers ─────────────────────────────────────────────────────────────

def sort_by_station():
    """Sort visible traces alphabetically by station code (not network)."""
    unique = _st.state["unique_traces"]
    if not unique:
        return
    unique[:] = sorted(unique, key=lambda tr: tr.stats.station)
    build_figure()
    redraw()
    _refresh_picks()


def sort_by_distance():
    """Sort visible traces by distance from event origin, then alphabetically by station."""
    unique = _st.state["unique_traces"]
    if not unique:
        return
    unique[:] = sorted(unique, key=lambda tr: (get_distance(tr), tr.stats.station))
    build_figure()
    redraw()
    _refresh_picks()


def sort_by_channel():
    """Sort visible traces alphabetically by channel code, then by
    distance from the event origin, then station (no origin → station)."""
    unique = _st.state["unique_traces"]
    if not unique:
        return
    unique[:] = sorted(unique, key=lambda tr: (tr.stats.channel,
                                               get_distance(tr),
                                               tr.stats.station))
    build_figure()
    redraw()
    _refresh_picks()


def sort_by_data_type():
    """Sort visible traces by data type — seismic, infrasound,
    hydroacoustic, weather, other — then by distance from the event origin
    (nearest first), then station, then channel (no origin → station order).  Types use
    the same channel rules as the bulletin dialog's type filter."""
    unique = _st.state["unique_traces"]
    if not unique:
        return
    from ..dialogs.bulletin_dialog import (
        _is_seis, _is_infra, _is_hydro, _is_weather)

    def _type_rank(chan):
        for rank, test in enumerate((_is_seis, _is_infra, _is_hydro,
                                     _is_weather)):
            if test(chan):
                return rank
        return 4
    unique[:] = sorted(unique, key=lambda tr: (_type_rank(tr.stats.channel),
                                               get_distance(tr),
                                               tr.stats.station,
                                               tr.stats.location,
                                               tr.stats.channel))
    build_figure()
    redraw()
    _refresh_picks()


def sort_by_locid():
    """Sort visible traces by location code, then by distance from the
    event origin, then station, then channel — for stations like QSPA whose
    loc ids run 00-80 (no origin → station order)."""
    unique = _st.state["unique_traces"]
    if not unique:
        return
    unique[:] = sorted(unique, key=lambda tr: (tr.stats.location,
                                               get_distance(tr),
                                               tr.stats.station,
                                               tr.stats.channel))
    build_figure()
    redraw()
    _refresh_picks()


def sort_by_magnitude():
    """Sort visible traces by event magnitude, largest first.

    Each trace is matched to the loaded origin whose time falls inside the
    trace's span (the bulletin-download layout: one event window per trace).
    Magnitude preference mirrors the event bar: origin mb/ms/ml, then the
    netmag table.  Traces with no matching magnitude sort last, by station.
    """
    unique = _st.state["unique_traces"]
    if not unique:
        return
    db = _st._db[0]
    origins = []
    if db is not None:
        try:
            origins = db.get_origins()
        except Exception as e:
            _dbg(1, f"sort_by_magnitude get_origins swallowed: {e}")
    _mag_cache = {}

    def _orig_mag(o):
        orid = int(o.get('orid', -1))
        if orid in _mag_cache:
            return _mag_cache[orid]
        m = None
        for k in ('mb', 'ms', 'ml'):
            v = o.get(k, -999.0)
            if v is not None and v != -999.0:
                m = float(v)
                break
        if m is None and db is not None:
            try:
                nm = db.get_netmag_for_origin(orid)
                if nm:
                    m = float(nm[0].get('magnitude'))
            except Exception:
                pass
        _mag_cache[orid] = m
        return m

    def _mag_of(tr):
        ts, te = float(tr.stats.starttime), float(tr.stats.endtime)
        for o in origins:
            ot = float(o.get('time') or 0)
            if ts <= ot <= te:
                m = _orig_mag(o)
                if m is not None:
                    return m
        return None

    mags = {id(tr): _mag_of(tr) for tr in unique}
    unique[:] = sorted(unique, key=lambda tr: (mags[id(tr)] is None,
                                               -(mags[id(tr)] or 0.0),
                                               tr.stats.station))
    build_figure()
    redraw()
    _refresh_picks()
    n_m = sum(1 for m in mags.values() if m is not None)
    set_status(f"Sorted by magnitude (largest first) — "
               f"{n_m}/{len(unique)} traces matched an origin magnitude.")


def sort_by_time():
    """Sort traces by wfdisc start time, then station name.

    Groups traces from the same time window together vertically,
    with alphabetical ordering within each time group.
    """
    unique = _st.state["unique_traces"]
    if not unique:
        return
    unique[:] = sorted(unique, key=lambda tr: (float(tr.stats.starttime),
                                                tr.stats.station))
    build_figure()
    redraw()
    _refresh_picks()


# ── Alignment modes ──────────────────────────────────────────────────────────

def _rebase_cursors(x0, x1):
    """Move active cursor overlays into the new x-range after an alignment
    switch.  They survive build_figure (re-added at canvas.py cursor
    re-add block) but keep coordinates from the OLD frame — a dual cursor
    placed at an epoch (~1.8e9 s) is invisible in a relative (t=0) view,
    and pressing 'd' then removes the unseen region, looking dead."""
    cx = (x0 + x1) / 2.0
    span = (x1 - x0) / 8.0
    reg = _st._dual_region[0]
    if reg is not None:
        try:
            r0, r1 = reg.getRegion()
            if not (x0 <= r0 and r1 <= x1):
                reg.setRegion([cx - span, cx + span])
        except Exception as e:
            _dbg(1, f"_rebase_cursors dual swallowed: {e}")
    line = _st._ref_line[0]
    if line is not None:
        try:
            if not (x0 <= float(line.value()) <= x1):
                line.setPos(cx)
        except Exception as e:
            _dbg(1, f"_rebase_cursors ref swallowed: {e}")


def align_absolute():
    """Align traces on real (absolute) UTC time — default mode.

    x-axis shows UTC timestamps; traces appear at their true times.
    If traces start at different times, they are offset horizontally.
    """
    unique = _st.state["unique_traces"]
    if not unique:
        return
    # Remove any per-trace time shifts
    for tr in unique:
        if hasattr(tr, '_time_shift'):
            del tr._time_shift
    _st.state["_align_mode"] = "absolute"
    _st.state.pop("_align_phase", None)
    # Recompute xlim from true times
    all_t0 = [tr.stats.starttime.timestamp for tr in unique]
    all_t1 = [tr.stats.endtime.timestamp   for tr in unique]
    _st.state["xlim_global"] = (min(all_t0), max(all_t1))
    _st.state["cache"] = {}   # force reprocess to get original time arrays
    _st._pending_xlim[0] = None
    pw = _st.state.get("canvas")
    if pw is not None:
        pw.setXRange(min(all_t0), max(all_t1), padding=0)
    build_figure()
    _rebase_cursors(min(all_t0), max(all_t1))
    redraw()
    _refresh_picks()
    set_status("Aligned on absolute UTC time")


def align_relative():
    """Align traces on first sample — all traces start at t=0.

    x-axis shows elapsed seconds from each trace's start.  The longest
    trace defines the x-range.  Useful for comparing waveform shape
    across traces that start at different absolute times.
    """
    unique = _st.state["unique_traces"]
    if not unique:
        return
    # Store per-trace time shift: how much to subtract from epoch times
    for tr in unique:
        tr._time_shift = float(tr.stats.starttime)
    _st.state["_align_mode"] = "relative"
    _st.state.pop("_align_phase", None)
    # xlim: 0 to max duration
    max_dur = max(float(tr.stats.endtime) - float(tr.stats.starttime)
                  for tr in unique)
    _st.state["xlim_global"] = (0.0, max_dur)
    _st.state["cache"] = {}   # force reprocess to apply time shifts
    # Clear pending x-range so build_figure doesn't restore the old
    # epoch-timestamp view window over our new (0, max_dur) range.
    _st._pending_xlim[0] = None
    pw = _st.state.get("canvas")
    if pw is not None:
        pw.setXRange(0.0, max_dur, padding=0)
    build_figure()
    _rebase_cursors(0.0, max_dur)
    redraw()
    _refresh_picks()
    set_status("Aligned relative to first sample (t=0)")


def align_on_pick():
    """Align traces on an analyst-chosen phase pick.

    Shows a popup of the distinct phases present in the current pick set
    (with per-trace counts) — the analyst MUST choose one (conscious
    decision, always; even a single phase shows the popup).  Every trace
    with a pick of that phase is shifted so its pick lands at a common
    positive offset (the selected trace's pick offset from its start, or
    the median offset if nothing is selected).  Traces without that phase
    fall back to plain relative (t=0) alignment.

    Internally this is relative mode with per-trace anchors: the x-axis
    is small seconds, so cursors, PSD windows and the correlator all
    inherit the alignment via _align_mode == "relative".
    """
    unique = _st.state["unique_traces"]
    if not unique:
        return
    picks = list(getattr(_st, "_db_picks", None) or [])
    if not picks:
        set_status("Align on Pick: no picks loaded.")
        return

    # Match each pick to a loaded trace (slot_id exact, station fallback —
    # same resolution order picks.py uses to draw markers).
    by_slot = {slot_id(tr): tr for tr in unique}
    by_sta = {}
    for tr in unique:
        by_sta.setdefault(tr.stats.station, []).append(tr)
    from ..picks import trace_matches_chan

    def _lane_of(p):
        """The pick's lane: its slot, else the station trace whose channel
        matches the pick's chan, else the station's first trace."""
        tr = by_slot.get(p.get('slot_id'))
        if tr is not None:
            return tr
        cands = by_sta.get(p.get('sta')) or []
        chan = p.get('chan')
        if chan:
            for c in cands:
                if trace_matches_chan(c, chan):
                    return c
        return cands[0] if cands else None

    # phase -> {trace slot_id: earliest pick epoch of that phase}
    ph_times = {}
    for p in picks:
        t, ph = p.get('time'), p.get('phase')
        if t is None or not ph:
            continue
        tr = _lane_of(p)
        if tr is None:
            continue
        if not (float(tr.stats.starttime) <= t <= float(tr.stats.endtime)):
            continue   # bulletin arrival for a different event window
        sid = slot_id(tr)
        d = ph_times.setdefault(ph, {})
        if sid not in d or t < d[sid]:
            d[sid] = float(t)
    if not ph_times:
        set_status("Align on Pick: no picks fall on the loaded traces.")
        return
    # "First P": each trace's earliest P-type pick, whatever its name at
    # that distance (Pg / Pn / Pb / P) — same idea as AutoPick First P
    from ..dialogs.autopick import FIRST_P, FIRST_P_NAMES
    first_p = {}
    for ph in FIRST_P_NAMES:
        for sid, t in ph_times.get(ph, {}).items():
            if sid not in first_p or t < first_p[sid]:
                first_p[sid] = t

    # Mandatory phase choice — popup at the mouse cursor.
    from PySide6.QtWidgets import QMenu
    from PySide6.QtGui import QCursor
    menu = QMenu(_st.main_window[0])
    menu.setStyleSheet(
        f"QMenu {{ background:{theme.get('BG_PANEL')}; "
        f"color:{theme.get('FG_TEXT')}; "
        f"border:1px solid {theme.get('BORDER')}; }}"
        f"QMenu::item:selected {{ background:{theme.get('BG_INPUT')}; }}")
    hdr = menu.addAction("Align on phase:")
    hdr.setEnabled(False)
    acts = {}
    if first_p:
        a = menu.addAction(f"{FIRST_P}   ({len(first_p)} traces — "
                           f"earliest of P / Pn / Pg / Pb)")
        acts[a] = FIRST_P
        menu.addSeparator()
    for ph in sorted(ph_times):
        a = menu.addAction(f"{ph}   ({len(ph_times[ph])} traces)")
        acts[a] = ph
    chosen = menu.exec(QCursor.pos())
    if chosen is None or chosen not in acts:
        set_status("Align on Pick cancelled.")
        return
    ph = acts[chosen]
    align_on_pick_phase(ph, first_p if ph == FIRST_P else ph_times[ph])


def align_on_pick_phase(phase, times):
    """Core of align_on_pick: shift traces so *times* (slot_id → pick
    epoch) land at a common offset.  Split out so tests and the
    correlator can align without the popup."""
    unique = _st.state["unique_traces"]

    # Anchor offset (seconds from trace start where the picks will land):
    # selected trace's pick offset first, median offset otherwise.
    offs = {}
    for tr in unique:
        sid = slot_id(tr)
        if sid in times:
            offs[sid] = times[sid] - float(tr.stats.starttime)
    sel = _st.state.get("selected_traces") or set()
    anchor = None
    for sid, off in offs.items():
        if sid in sel:
            anchor = off
            break
    if anchor is None:
        anchor = float(np.median(list(offs.values())))

    # Shift: picked traces anchor the pick at x=anchor.  An unpicked lane
    # of a station that HAS the pick on another channel (e.g. HHE/HHN when
    # Pg is on HHZ) takes that station's shift — same location first, else
    # same NET.STA (co-located sensors share the site clock) — so a
    # station's channels stay together.  Only stations with no pick of
    # the phase fall back to t=0 relative alignment.
    n_hit = 0
    by_loc, by_netsta = {}, {}
    for tr in unique:
        sid = slot_id(tr)
        if sid in times:
            tr._time_shift = times[sid] - anchor
            n_hit += 1
            k = (tr.stats.network, tr.stats.station)
            by_loc.setdefault(k + (tr.stats.location,), tr._time_shift)
            by_netsta.setdefault(k, tr._time_shift)
    n_follow = 0
    for tr in unique:
        if slot_id(tr) in times:
            continue
        k = (tr.stats.network, tr.stats.station)
        sh = by_loc.get(k + (tr.stats.location,), by_netsta.get(k))
        if sh is not None:
            tr._time_shift = sh
            n_follow += 1
        else:
            tr._time_shift = float(tr.stats.starttime)
    _st.state["_align_mode"] = "relative"
    _st.state["_align_phase"] = phase

    # x-range from the shifted spans (a trace with a long pre-pick buffer
    # may legitimately start at negative x).
    x0 = min(float(tr.stats.starttime) - tr._time_shift for tr in unique)
    x1 = max(float(tr.stats.endtime) - tr._time_shift for tr in unique)
    _st.state["xlim_global"] = (x0, x1)
    _st.state["cache"] = {}   # force reprocess to apply time shifts
    _st._pending_xlim[0] = None
    pw = _st.state.get("canvas")
    if pw is not None:
        pw.setXRange(x0, x1, padding=0)
    build_figure()
    _rebase_cursors(x0, x1)
    redraw()
    _refresh_picks()
    set_status(f"Aligned on {phase}: {n_hit}/{len(unique)} traces have a "
               f"{phase} pick (picks at x = {anchor:.2f} s)"
               + (f", {n_follow} more follow their station" if n_follow else ""))


# ── Main redraw ───────────────────────────────────────────────────────────────

def redraw(*_):
    unique = _st.state["unique_traces"]
    if not unique:
        _show_placeholder()
        return
    if not _st.state["lines"]:
        # Preserve scroll_pos: paths that want a top-of-list reset (fresh
        # load, Load Origin, sorts) set scroll_pos=0 / call build_figure()
        # directly before redraw().  Filter changes must keep the analyst's
        # place — scroll_pos is already correct here.
        build_figure(preserve_scroll=True)
    # Safety: if the x-range is still at the default [0,1] but we have
    # real data, force it to xlim_global.  Catches timing races where
    # build_figure ran before data was available.  ABSOLUTE mode only:
    # legitimate epochs are ~1e9 so <1e6 means the default range, but in
    # relative (t=0) alignment every valid zoom is small seconds — the
    # heuristic fired on every box zoom and snapped the view back out.
    pw = _st.state.get("canvas")
    if (pw and _st.state.get("xlim_global")
            and _st.state.get("_align_mode") != "relative"):
        _xr = pw.viewRange()[0]
        if _xr[0] < 1e6:
            pw.setXRange(*_st.state["xlim_global"], padding=0)
            if _c.DEBUG:
                print(f"  [RD] forced xlim_global: {_st.state['xlim_global']}")
    ensure_cached(_visible_traces())
    refresh_traces()


def _show_placeholder():
    pw = _st.state.get("canvas")
    if pw:
        pw.clear()
        _st.state["lines"]      = {}
        _st.state["offsets"]    = {}
        _st.state["pens"]       = {}
        _st.state["labels"]     = {}
        _st.state["arrivals"]   = {}
        _st.state["separators"] = []
        _st.state["amp_scale_items"] = {}
        _st.state.pop("_last_tick_key", None)
        # Force info ruler to repaint with empty lane list
        ruler = _st.state.get("_info_ruler")
        if ruler is not None:
            ruler.update_lanes([])


# ── Filter UI helper (does NOT trigger apply callbacks) ───────────────────────

def _apply_filter_ui(fmin: float, fmax: float):
    """Push filter values into UI widgets silently (no redraw triggered)."""
    fmin_e = _st.state.get("_fmin_entry")
    fmax_e = _st.state.get("_fmax_entry")
    if fmin_e:
        fmin_e.blockSignals(True)
        fmin_e.setText(str(fmin))
        fmin_e.blockSignals(False)
    if fmax_e:
        fmax_e.blockSignals(True)
        fmax_e.setText(str(fmax))
        fmax_e.blockSignals(False)
    combo = _st._preset_combo[0]
    if combo is not None:
        combo.blockSignals(True)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)


# ── Load completion (GUI-thread slot) ─────────────────────────────────────────

def _finish_load(unique):
    """
    Runs on the GUI thread, dispatched via _sigs.loaded signal.

    Behaviour is controlled by state['load_mode']:
      'fresh'   — new data; reset filter, response, scroll, inventory
      'append'  — data appended to existing session; preserve all display state
      'restore' — project reopen; restore saved settings via pending project ref
    """
    from ..signals import _sigs_ref as _sr
    load_mode = _st.state.get('load_mode', 'fresh')
    n_files   = _st.state.pop("_n_loading_files", "?")

    if _c.DEBUG:
        print(f"\n  [FL] _finish_load mode={load_mode} n_unique={len(unique)} "
              f"stas={[tr.stats.station for tr in unique]}")
        print(f"  [FL] entry: resp_peaks={dict(_st._resp_peaks)} "
              f"inv={'yes('+','.join(f'{n.code}.{s.code}' for n in _st._inventory[0] for s in n)+')' if _st._inventory[0] else 'None'}")

    # ── Always: update trace list and clear render state ──────────────────────
    # ── For append: merge new traces with existing (no dedup — slot_id
    #    system handles identity; duplicates are intentional) ──────────────
    if load_mode == 'append':
        existing = list(_st.state.get("unique_traces", []))
        unique = existing + list(unique)

    # ── Always: update trace list and clear render state ──────────────────────
    _st.state["unique_traces"] = unique
    _st.state["cache"]         = {}
    # Preserve existing sac_file_map entries on append; only clear on fresh/restore
    # (restore re-fills hidden_traces from provenance)
    if load_mode != 'append':
        _st._sac_file_map.clear()
        _st.state["hidden_traces"] = []
    for tr in unique:
        sid = slot_id(tr)
        if hasattr(tr, '_file_path'):
            _st._sac_file_map[sid] = tr._file_path
            if _c.DEBUG:
                print(f"  [FL] sac_file_map: slot {sid} ({tr.stats.station}) → {tr._file_path}")
        elif sid not in _st._raw_trace_data:
            if hasattr(tr.data, '__len__') and len(tr.data) > 0:
                _st._raw_trace_data[sid] = tr.data.copy()
                if _c.DEBUG:
                    print(f"  [FL] raw_snap saved inline for slot {sid} ({tr.stats.station})")
    _st.state["lines"]         = {}
    _st.state["offsets"]       = {}
    _st.state["pens"]          = {}
    _st.state["arrivals"]      = {}
    _st.state["separators"]    = []
    _st.state.pop("_last_tick_key", None)
    _st._trace_scales.clear()
    if load_mode == 'append':
        current_sids = {slot_id(tr) for tr in
                        unique + list(_st.state.get("hidden_traces") or [])}
        for sid in list(_st._resp_peaks.keys()):
            if sid not in current_sids:
                del _st._resp_peaks[sid]
        for sid in list(_st._raw_trace_data.keys()):
            if sid not in current_sids:
                del _st._raw_trace_data[sid]
        # Prune resp_stas to only stations still present (station-keyed)
        current_sta = {tr.stats.station for tr in unique}
        _resp_stas = _st.state.get("resp_stas")
        if _resp_stas is not None:
            _st.state["resp_stas"] = _resp_stas & current_sta
            _st.state["remove_response"] = bool(_st.state["resp_stas"])
        if _c.DEBUG:
            print(f"  [FL] append: kept resp_peaks={dict(_st._resp_peaks)}"
                  f"  resp_stas={_st.state.get('resp_stas')}")
    else:
        _st._resp_peaks.clear()
        _st._raw_trace_data.clear()
        _st.state["resp_stas"] = set()
        if _c.DEBUG:
            print(f"  [FL] {load_mode}: cleared resp_peaks, raw_trace_data, resp_stas")

    # ── Mode-specific: filter / response / scroll ─────────────────────────────
    if load_mode == 'fresh':
        # New data — start clean
        _st._inventory[0]             = None
        _st.state["freqmin"]          = 0.0
        _st.state["freqmax"]          = 0.0
        _st.state["remove_response"]  = False
        _st.state["resp_stas"]        = set()
        _st.state.pop("resp_output_display", None)
        _st.state["scroll_pos"]       = 0
        _apply_filter_ui(0.0, 0.0)

    elif load_mode == 'append':
        # Appended data — preserve filter, response, inventory, scroll
        # Just invalidate the cache (already done above) and redraw.
        pass

    elif load_mode == 'restore':
        # Project reopen — restore saved settings then clear the pending ref
        proj = _st.state.pop('_pending_project_restore', None)
        if proj is not None:
            try:
                from ..analysis.project import restore_session_to_state
                restore_session_to_state(proj)
            except Exception as exc:
                print(f"  _finish_load restore: {exc}")
            # Re-stamp slot_ids and per-slot state from provenance
            try:
                from ..analysis.project import load_provenance, apply_provenance
                prov = load_provenance(proj)
                if prov:
                    apply_provenance(prov)
                    # Provenance may have replaced unique_traces (with copies
                    # for duplicates) and re-stamped slot_ids — rebuild the
                    # sac_file_map and raw_trace_data with the new ids.
                    unique = _st.state["unique_traces"]
                    _st._sac_file_map.clear()
                    for tr in unique + list(_st.state.get("hidden_traces") or []):
                        sid = slot_id(tr)
                        if hasattr(tr, '_file_path'):
                            _st._sac_file_map[sid] = tr._file_path
                        elif sid not in _st._raw_trace_data:
                            if hasattr(tr.data, '__len__') and len(tr.data) > 0:
                                _st._raw_trace_data[sid] = tr.data.copy()
            except Exception as exc:
                print(f"  _finish_load provenance: {exc}")
            # Reload bookkeeping isn't an analyst edit — a freshly opened
            # project starts clean (unless it was crash-recovered).
            if not getattr(proj, 'recovered', False):
                proj.dirty = False
        # Re-sort now that origin coords are restored (sort never ran because
        # event_lat was still None when _finish_load was entered).
        unique = _st.state["unique_traces"]   # may have been replaced by provenance
        if _st.state["event_lat"] is not None:
            unique[:] = sorted(unique, key=lambda tr: (get_distance(tr), tr.stats.station))

    # ── xlim: fresh/restore reset to data extent; append keeps current view ──
    all_t0 = [tr.stats.starttime.timestamp for tr in unique]
    all_t1 = [tr.stats.endtime.timestamp   for tr in unique]
    if all_t0:
        _st.state["xlim_global"] = (min(all_t0), max(all_t1))
        # Apply immediately — build_figure may have already run with
        # pyqtgraph's default [0,1] range before data was available.
        pw = _st.state.get("canvas")
        if pw is not None:
            pw.setXRange(min(all_t0), max(all_t1), padding=0)
    else:
        _st.state["xlim_global"] = None

    if load_mode != 'append':
        _st.state["scroll_pos"] = _st.state.get("scroll_pos", 0)

    # ── Origin from SAC headers (only when no origin is set yet) ─────────────
    if _st.state["event_lat"] is None and unique:
        tr0 = unique[0]
        sac = getattr(tr0.stats, "sac", {})
        evla = sac.get("evla", -12345)
        evlo = sac.get("evlo", -12345)
        if evla != -12345 and evlo != -12345:
            kevnm    = sac.get("kevnm", "").strip()
            o_marker = sac.get("o", -12345)
            # set_event emits origin_changed — the app-level subscriber sorts
            # unique_traces in place (same list as `unique`), retitles, redraws.
            from ..actions import set_event
            from ..datasources.sac import sac_reftime
            set_event(float(evla), float(evlo),
                      (sac_reftime(tr0) + float(o_marker))
                      if o_marker != -12345 else None,
                      kevnm if kevnm and kevnm != "-12345" else "")
            set_status("Event info loaded from SAC headers")
            try:
                from ..trace_io import _maybe_add_origin_to_db
                _maybe_add_origin_to_db()
            except Exception as e:
                _dbg(1, f"plot.canvas._finish_load swallowed: {e}")

    n = len(unique)
    if _st.n_show_entry[0] is not None:
        _st.n_show_entry[0].setText(str(n))
    _st.state["n_show"] = n
    # Fit the lane count to the data WITHOUT auto-expanding past the
    # user's setting: shrink when fewer traces than lanes, but a large
    # load must not balloon to MAX_VISIBLE_LANES lanes (it made the whole
    # tool slow) — the analyst can still pick more lanes from the combo.
    from ..constants import VISIBLE_LANES as _DEFAULT_VL
    _st.VISIBLE_LANES = min(n, max(_st.VISIBLE_LANES, _DEFAULT_VL))
    _update_title()
    set_status(f"Loaded {n_files} files  ·  {n} unique stations  ·  rendering waveforms…")

    # ── Emit traces_changed — all subscribers react ───────────────────────────
    _s = _sr()
    if _s:
        try:
            _s.traces_changed.emit(load_mode)
        except Exception as e:
            _dbg(1, f"plot.canvas._finish_load swallowed: {e}")

    # Default to normalized amplitude (each trace fills its lane).
    # Record the mode too — anything that re-applies the "last" scale mode
    # (e.g. delete_selected_traces, filter changes) would otherwise fall
    # back to relative when the user never pressed a scale button.
    _st.state["_pending_equalize_waveforms"] = True
    _st.state["_last_scale_mode"] = "equalize"

    redraw()

    # On restore, refresh_traces() may have created placeholder line items
    # before the redraw() above, making redraw skip build_figure — the only
    # place the scrollbar range/thumb are synced to scroll_pos.  Sync
    # explicitly so a restored scroll position (e.g. saved mid-list) isn't
    # left with a stale thumb at 0 that snaps the view to the top on the
    # first scrollbar drag.
    _update_scrollbar_range()
    sb = _st._vscroll[0]
    if sb is not None:
        v = min(_st.state.get("scroll_pos", 0), sb.maximum())
        _st.state["scroll_pos"] = v
        _st._sb_guard[0] = True
        sb.setValue(v)
        _st._sb_guard[0] = False

    # ── Refresh EventBar on restore (reads DB, reflects current origins) ──────
    if load_mode == 'restore':
        if _st._event_bar[0] is not None:
            try:
                _st._event_bar[0].refresh()
            except Exception as e:
                _dbg(1, f"plot.canvas._finish_load swallowed: {e}")

    # ── Offer FDSN coordinate lookup for stations without coords ─────────────
    # Deferred so the prompt appears after the first paint; skipped on
    # project restore (metadata was saved with the project).
    if load_mode != 'restore':
        from PySide6.QtCore import QTimer

        def _coord_prompt():
            try:
                from ..dialogs.fetch_coords_dialog import maybe_prompt_fetch_coords
                maybe_prompt_fetch_coords()
            except Exception as e:
                _dbg(1, f"plot.canvas coord prompt swallowed: {e}")
        QTimer.singleShot(0, _coord_prompt)

    # ── Update map ────────────────────────────────────────────────────────────
    try:
        from ..dialogs.map_dialog import update_map
        update_map()
    except Exception as e:
        _dbg(1, f"plot.canvas._finish_load swallowed: {e}")

    # ── Load picks ────────────────────────────────────────────────────────────
    try:
        from ..picks import load_db_picks
        load_db_picks()
    except Exception as e:
        _dbg(1, f"plot.canvas._finish_load swallowed: {e}")

    # ── Load summary dialog (fresh loads with companion CSS only) ─────────────
    css_summary = _st.state.pop('_load_summary', {})
    has_css = any(css_summary.get(k, 0) for k in
                  ('arrival', 'origin', 'site', 'sitechan', 'sensor', 'instrument'))
    # A failed CSS import is always shown — otherwise the traces display
    # with an empty Wfdisc tab and no visible error
    if css_summary.get('import_error'):
        set_status("CSS import FAILED (rolled back) — see the load summary")
    if (has_css and load_mode == 'fresh') or css_summary.get('import_error'):
        try:
            from ..dialogs.load_summary_dialog import show_load_summary_dialog
            show_load_summary_dialog(len(unique), css_summary)
        except Exception as exc:
            print(f"  load summary dialog: {exc}")

    # ── Non-standard channel-name popup (any data source) ─────────────────────
    nonstandard = _st.state.pop('_nonstandard_channels', [])
    if nonstandard:
        try:
            from PySide6.QtWidgets import QMessageBox
            msg = QMessageBox(_st.main_window[0])
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle("Non-standard channel names")
            msg.setText("Some channel names are not standard FDSN codes. "
                        "They were loaded as-is.")
            msg.setInformativeText(
                "Loaded as-is:  " + ",  ".join(nonstandard) + "\n\n"
                "Channel-aware features use a heuristic for these: a 2nd "
                "character of 'D' is treated as pressure/infrasound; anything "
                "else is treated as seismic. To fully support an exotic "
                "channel type, add its code in gwv/constants.py.")
            msg.exec()
        except Exception as exc:
            print(f"  nonstandard-channel popup: {exc}")


def _update_title():
    win = _st.main_window[0]
    if win is None:
        return
    parts = ["Geophysical Waveform Viewer"]
    if _st.state["event_label"]:
        parts.append(_st.state["event_label"])
    elif _st.state["event_lat"] is not None:
        parts.append(f"{_st.state['event_lat']:.3f}°N  {_st.state['event_lon']:.3f}°E")
        from ..analysis.feregion import region_label
        _reg = region_label(_st.state['event_lat'], _st.state['event_lon'])
        if _reg:
            parts.append(_reg)
    n = len(_st.state["unique_traces"])
    if n:
        parts.append(f"{n} stations")
    _proj = _st._project[0]
    if _proj is not None:
        parts.insert(1, _proj.name)
    title = "  ·  ".join(parts)
    if _proj is not None and getattr(_proj, 'dirty', False):
        title = "• " + title
    win.setWindowTitle(title)


# ── Scrollbar helpers ─────────────────────────────────────────────────────────

def _update_scrollbar_range():
    sb = _st._vscroll[0]
    if sb is None:
        return
    n       = min(len(_st.state["unique_traces"]), _st.state["n_show"])
    max_val = max(0, n - _st.VISIBLE_LANES)
    sb.setRange(0, max_val)
    sb.setPageStep(_st.VISIBLE_LANES)
    sb.setSingleStep(1)
    sb.setEnabled(max_val > 0)


def _on_scrollbar_moved(value):
    if _st._sb_guard[0]:
        return
    _st.state["scroll_pos"] = value
    redraw()
    _refresh_picks()


def _sync_scrollbar(*_):
    sb = _st._vscroll[0]
    if _st._sb_guard[0] or sb is None:
        return
    _st._sb_guard[0] = True
    sb.setValue(_st.state.get("scroll_pos", 0))
    _st._sb_guard[0] = False


# ── Horizontal (time) scrollbar ───────────────────────────────────────────────
# The bar pans the view x-range within xlim_global.  QScrollBar is integer-
# valued, so the position is mapped onto _HSB_TICKS ticks of the full data
# span — works identically for epoch seconds (absolute) and small relative
# seconds.  _hsb_guard breaks the setXRange ↔ setValue feedback loop.

_HSB_TICKS = 10000


def _update_hscrollbar(*_):
    """Sync the thumb to the current view x-range (sigXRangeChanged)."""
    sb = _st._hscroll[0]
    if sb is None or _st._hsb_guard[0]:
        return
    pw = _st.state.get("canvas")
    gl = _st.state.get("xlim_global")
    if pw is None or not gl or not _st.state["unique_traces"]:
        sb.setRange(0, 0)
        sb.setEnabled(False)
        return
    g0, g1 = gl
    span = g1 - g0
    if span <= 0:
        sb.setRange(0, 0)
        sb.setEnabled(False)
        return
    v0, v1 = pw.viewRange()[0]
    vis = v1 - v0
    _st._hsb_guard[0] = True
    try:
        if vis >= span:
            sb.setRange(0, 0)
            sb.setEnabled(False)
            return
        page = max(1, int(round(vis / span * _HSB_TICKS)))
        max_val = _HSB_TICKS - page
        val = int(round((v0 - g0) / span * _HSB_TICKS))
        sb.setRange(0, max_val)
        sb.setPageStep(page)
        sb.setSingleStep(max(1, page // 10))
        sb.setValue(max(0, min(max_val, val)))
        sb.setEnabled(True)
    finally:
        _st._hsb_guard[0] = False


def _on_hscrollbar_moved(value):
    """Live pan: move the view window to the thumb position."""
    if _st._hsb_guard[0]:
        return
    pw = _st.state.get("canvas")
    gl = _st.state.get("xlim_global")
    if pw is None or not gl:
        return
    g0, g1 = gl
    span = g1 - g0
    if span <= 0:
        return
    v0, v1 = pw.viewRange()[0]
    vis = v1 - v0
    x0 = g0 + (value / _HSB_TICKS) * span
    _st._hsb_guard[0] = True
    try:
        pw.setXRange(x0, x0 + vis, padding=0)
    finally:
        _st._hsb_guard[0] = False


def _refresh_picks():
    """Reposition pick markers and predicted-arrival overlays after a scroll."""
    try:
        from ..picks import refresh_picks
        refresh_picks()
    except Exception as e:
        _dbg(1, f"plot.canvas._refresh_picks swallowed: {e}")
    try:
        from ..predictions import redraw_predictions
        redraw_predictions()
    except Exception as e:
        _dbg(1, f"plot.canvas._refresh_picks swallowed: {e}")


def scroll_traces_up(*_):
    v = _st.state.get("scroll_pos", 0)
    if v <= 0:
        return
    _st.state["scroll_pos"] = v - 1
    _sync_scrollbar()
    redraw()
    _refresh_picks()


def scroll_traces_down(*_):
    n   = min(len(_st.state["unique_traces"]), _st.state["n_show"])
    v   = _st.state.get("scroll_pos", 0)
    cap = max(0, n - _st.VISIBLE_LANES)
    if v >= cap:
        return
    _st.state["scroll_pos"] = v + 1
    _sync_scrollbar()
    redraw()
    _refresh_picks()
