# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
predictions.py — Predicted-arrival overlays.

Both prediction families are computed per station and drawn on every lane
regardless of channel type (ground-coupled infrasound on seismic channels
and air-to-ground coupling on infrasound channels are both legitimate);
the per-phase checkboxes are the only draw-time filter.

Infrasound predictions:
  Kulichkov mode — semi-transparent celerity windows per atmospheric waveguide
    (Kulichkov, 2000):
      Iw  tropospheric   310–330 m/s
      Is  stratospheric  280–320 m/s
      It  thermospheric  180–300 m/s
  IDC-style mode — single-celerity tick using non-overlapping range bins
    (after Brachet et al., 2010; values not checked against the chapter text):
      330 m/s for range < 133 km
      295 m/s for 133–2222 km
      303 m/s for range > 2222 km

Seismic predictions:
  ObsPy TauP travel times (model selectable: iasp91 / ak135 / prem) for the
  ray-theoretical phases, plus fixed group-velocity / celerity phases that
  TauP cannot compute (Lg, LQ, LR, T, I).

Computation runs on a worker thread; results return on the bus signal
`predicts_done` (queued to the GUI thread).  A generation counter discards
stale results when the origin changes mid-computation.

Bus wiring (done in app.py):
  origin_changed / traces_changed → recompute()
  predicts_done                   → _on_predicts_done
"""
from gwv.constants import dbg as _dbg
import threading

import time
import pyqtgraph as pg
from PySide6.QtCore import QRectF, QPointF, Qt
from PySide6.QtGui import QFont, QColor, QPen, QFontMetricsF

from . import state as _st
from .signals import _sigs_ref

# ── Infrasound display modes ───────────────────────────────────────────────────
# kulichkov — celerity windows per waveguide; idc — single-celerity bin ticks
MODES = ("kulichkov", "idc")
_mode  = ["kulichkov"]
_model = ["iasp91"]      # TauP model name: iasp91 | ak135 | prem

# ── Infrasound celerity windows (Kulichkov, 2000) — km/s ──────────────────────
_KULICHKOV_WINDOWS = [
    # (label, c_min, c_max, fill RGBA)
    ("Iw", 0.310, 0.330, (88, 166, 255, 55)),   # tropospheric  (blue)
    ("Is", 0.280, 0.320, (63, 185, 80, 55)),    # stratospheric (green)
    ("It", 0.180, 0.300, (210, 153, 34, 45)),   # thermospheric (amber)
]

# ── IDC-style celerities (after Brachet et al., 2010) — km/s ───────────────────
# Non-overlapping RANGE BINS — one celerity applies per station distance,
# so exactly ONE tick is drawn per lane (not three; three implied three
# distinct arrivals, which is not what the IDC scheme means).  Labels
# mirror the Kulichkov waveguide branches so the Iw/Is/It toggles work.
#   (label, max_range_km, celerity)
_IDC_CELERITY_BINS = [
    ("Iw",  133.0, 0.330),   # range < 133 km
    ("Is", 2222.0, 0.295),   # 133–2222 km
    ("It", float("inf"), 0.303),   # range > 2222 km
]


# ── Seismic phases ─────────────────────────────────────────────────────────────
# Computed by TauP (ray-theoretical, model-dependent):
_TAUP_PHASES = [
    "P", "S", "pP", "sP", "Pg", "Pn", "Sn", "PmP",
    "PcP", "ScS", "PcS", "ScP", "PP", "SS", "Pdiff",
    "PKP", "PKiKP", "PKIKP", "SKS",
]
# At local distances (source above the receiver depth turning point,
# ≲ 0.5°) TauP names the direct crustal arrivals with the upgoing-leg
# codes 'p'/'s' and returns NO P/Pg/S at all — request them too and fold
# into the standard names so local events still get direct-phase
# predictions (canvas ticks and AutoPick both go through this).
_TAUP_UPGOING = {"p": ("Pg", "P"), "s": ("S",)}


def _fold_upgoing(first: dict) -> dict:
    """Fold TauP upgoing-leg arrivals ('p'/'s') into the standard phase
    names (earliest time wins).  *first* maps phase name → time (relative
    or absolute — only compared within itself).  Mutates and returns it."""
    for up, alts in _TAUP_UPGOING.items():
        t = first.pop(up, None)
        if t is None:
            continue
        for name in alts:
            if name not in first or t < first[name]:
                first[name] = t
    return first
# TauP's generic 'P' is the first downgoing P ray wherever it turns, so at
# local/regional distances it is the SAME arrival as Pg or Pn (same time)
# — drawn and offered only under those names there.  Where it is a
# DISTINCT arrival it stays: the upper-mantle P that overtakes Pn beyond
# ~15° (iasp91), and teleseismic P.  Time-based, so any velocity model
# works.  Only predictions follow this: the locator asks TauP by each
# pick's OWN phase name, so existing 'P' picks locate exactly as before.
SAME_ARRIVAL = {'P': ('Pg', 'Pn', 'Pb'), 'S': ('Sn',)}
# s: closer than this = one arrival, two names.  S is ~√3 slower than P,
# so the same ray separation is ~1.73× the time — scale its threshold.
SAME_ARRIVAL_SEP = {'P': 0.5, 'S': 0.9}


def _drop_same_arrival(first: dict) -> dict:
    """Drop 'P' / 'S' where they duplicate Pg/Pn/Pb / Sn.  *first* maps phase → time
    (relative or absolute — only compared within itself).  Mutates/returns."""
    for ph, twins in SAME_ARRIVAL.items():
        t = first.get(ph)
        sep = SAME_ARRIVAL_SEP.get(ph, 0.5)
        if t is not None and any(first.get(n) is not None
                                 and abs(first[n] - t) < sep
                                 for n in twins):
            first.pop(ph)
    return first


# Not in TauP — fixed group velocities / celerities (km/s).  Tune here.
_GV_PHASES = [
    ("Lg", 3.5),
    ("Rg", 3.1),    # short-period fundamental Rayleigh (matches geiger)
    ("LQ", 4.4),    # Love,    teleseismic 20 s convention
    ("LR", 3.7),    # Rayleigh, teleseismic 20 s convention
    ("T",  1.48),   # SOFAR hydroacoustic
    ("I",  0.33),   # surface-coupled infrasound on seismic channels
]

# Full per-phase lists for the selection dialog, grouped semantically.
# The dialog renders each group as a titled section with All/None buttons;
# SEISMIC_PHASES stays the flat list the overlay code iterates.
SEISMIC_PHASE_GROUPS = [
    ("Regional / direct",     ["P", "S", "Pg", "Pn", "Sn", "Lg", "Rg", "PmP"]),
    ("Depth phases",          ["pP", "sP"]),
    ("Multiples / mantle",    ["PP", "SS", "PcP", "PcS", "ScP", "ScS", "Pdiff"]),
    ("Core phases",           ["PKP", "PKiKP", "PKIKP", "SKS"]),
    ("Surface waves",         ["LQ", "LR"]),
    ("Coupled / hydroacoustic", ["T", "I"]),
]
SEISMIC_PHASES = [p for _, _ps in SEISMIC_PHASE_GROUPS for p in _ps]
INFRA_PHASES   = ["Iw", "Is", "It"]

# ── Per-phase visibility — every phase individually selectable ─────────────────
# Unset/False = hidden.  Default: nothing selected (overlay off).
_phase_enabled: dict = {}


def set_phase(phase: str, on: bool):
    """Toggle one predicted phase on/off (draw-time filter; instant)."""
    _phase_enabled[phase] = bool(on)
    # Draws cached lanes immediately; lazily computes any uncached visible ones.
    redraw_predictions()


def is_phase_enabled(phase: str) -> bool:
    return _phase_enabled.get(phase, False)


def any_phase_enabled() -> bool:
    return any(_phase_enabled.values())

# ── Drawing constants ──────────────────────────────────────────────────────────
_PRED_Z       = 20                      # below picks (Z=30), above traces
_PRED_TICK_H  = 0.38                    # tick extends downward from baseline
_LANE_HALF_H  = 0.45                    # window rect half-height in lane units
# Tick/label color is resolved at draw time from canvas.contrast_color() so the
# overlay always stands out against the active waveform palette.

# ── Overlay items ─────────────────────────────────────────────────────────────
# Two persistent items draw EVERYTHING (windows; ticks + labels) for the
# visible lanes, each in one paint pass in device pixels.  The old code
# created one PlotDataItem + one TextItem per phase per lane and deleted /
# recreated them on every scroll step — 160–600 items, 0.4–1.2 s per step.
# Painting in device pixels (after resetTransform) also sidesteps Qt's
# single-float paint precision at epoch-scale x (~1.7e9 s).

class _PredOverlay(pg.GraphicsObject):
    """kind 'win': [(x0, x1, y_lo, y_hi, rgba, label)] — filled windows with
    a label at the top-left.  kind 'tick': [(x, y_top, y_bot, label)] —
    vertical ticks with the label hanging centred below."""

    def __init__(self, kind):
        super().__init__()
        self.kind = kind
        self.items = []
        self.color = QColor(255, 255, 255)
        self.font = QFont("Courier", 11)
        self._fm = QFontMetricsF(self.font)

    def set_items(self, items, color=None):
        self.items = items
        if color is not None:
            self.color = pg.mkColor(color)   # any form pg.mkPen accepted
        self.update()

    def boundingRect(self):
        vb = self.getViewBox()
        if vb is None:
            return QRectF()
        return vb.viewRect()            # always covers what is visible

    def viewRangeChanged(self):
        self.prepareGeometryChange()    # bounding rect follows the view
        self.update()

    def paint(self, p, *args):
        if not self.items:
            return
        tr = p.transform()              # data → device (double precision)
        p.save()
        p.resetTransform()
        p.setFont(self.font)
        asc = self._fm.ascent()
        if self.kind == 'win':
            p.setPen(Qt.PenStyle.NoPen)
            for x0, x1, y0, y1, rgba, _lbl in self.items:
                a = tr.map(QPointF(x0, y1)); b = tr.map(QPointF(x1, y0))
                p.fillRect(QRectF(a, b).normalized(), QColor(*rgba))
            for x0, x1, y0, y1, rgba, lbl in self.items:
                a = tr.map(QPointF(x0, y1)); b = tr.map(QPointF(x1, y0))
                r = QRectF(a, b).normalized()
                p.setPen(QColor(rgba[0], rgba[1], rgba[2], 230))
                p.drawText(QPointF(r.left() + 2.0, r.top() + asc), lbl)
        else:
            p.setPen(QPen(self.color, 1.2))
            for x, yt, yb, _lbl in self.items:
                p.drawLine(tr.map(QPointF(x, yt)), tr.map(QPointF(x, yb)))
            p.setPen(self.color)
            for x, yt, yb, lbl in self.items:
                b = tr.map(QPointF(x, yb))
                w = self._fm.horizontalAdvance(lbl)
                p.drawText(QPointF(b.x() - 0.5 * w, b.y() + asc), lbl)
        p.restore()


_overlay = {'win': None, 'tick': None}


def _ensure_overlays(pw):
    """The two overlay items on *pw* — (re)added after pw.clear() rebuilds."""
    out = []
    for kind, z in (('win', _PRED_Z - 1), ('tick', _PRED_Z + 1)):
        it = _overlay[kind]
        if it is None or it.scene() is not pw.scene():
            it = _PredOverlay(kind)
            it.setZValue(z)
            pw.addItem(it)
            _overlay[kind] = it
        out.append(it)
    return out


# ── Module state ──────────────────────────────────────────────────────────────
# One entry per station containing BOTH infrasound windows/ticks and seismic
# ticks — drawn on every lane regardless of channel type (ground-coupled
# infrasound on seismic and vice versa are legitimate); the per-phase
# checkboxes are the only draw-time filter.
_results = {}    # sta → {"windows": [(lbl, t0, t1, rgba)], "ticks": [(phase, t)]}
_seq     = [0]   # generation counter for async results
_pending = set() # stations queued in an in-flight worker (avoid double-spawn)
# TauP models come from analysis/velmodel (one app-wide cache; saved local
# models such as PANDA resolve to their .npz).  A rebuilt model that is the
# current choice invalidates the predicted-arrival cache.
def _on_model_built(name):
    if name == _model[0]:
        recompute()


# ── Mode / model setters ───────────────────────────────────────────────────────

def set_mode(mode: str):
    if mode not in MODES:
        return
    _mode[0] = mode
    recompute()


def get_mode() -> str:
    return _mode[0]


def set_model(name: str):
    _model[0] = name
    recompute()


def get_model() -> str:
    return _model[0]


# ── Compute ────────────────────────────────────────────────────────────────────

def recompute(*_):
    """Invalidate the cache and recompute for the visible lanes.

    Called on origin_changed, traces_changed, and mode/model changes.
    Computation is lazy: only stations in the current scroll window are
    computed (results cached); scrolling fills in further lanes on demand.
    """
    clear_predictions()
    _results.clear()
    _pending.clear()
    _seq[0] += 1   # any in-flight worker is now stale
    redraw_predictions()


_EMIT_BATCH = 10   # stations per partial result after the visible ones


def _compute_async(trs, first_n=None):
    """Spawn a worker computing predictions for the given (visible) traces.

    *trs* is ordered visible-first; the first *first_n* stations are
    emitted as soon as they are done, the rest in _EMIT_BATCH batches.
    Snapshots (sta, chan, dist_km) on the GUI thread — trace objects and
    event state must not be touched from the worker.
    """
    from .constants import DEBUG
    if (_st.state["event_lat"] is None or _st.state["event_lon"] is None
            or _st.state["event_time"] is None):
        if DEBUG: print("  [PRED] compute: no event origin set — skipping")
        return

    from .dsp import get_distance
    t0    = float(_st.state["event_time"])
    depth = float(_st.state.get("event_depth") or 0.0)
    mode  = _mode[0]
    model_name = _model[0]
    seq   = _seq[0]

    jobs = []
    for tr in trs:
        sta = tr.stats.station
        if sta in _pending or sta in _results:
            continue   # duplicate lane (same station, another channel)
        d = get_distance(tr)
        if d >= 99999:
            # No coordinates — cache an empty entry so it isn't re-requested
            _results[sta] = {"windows": [], "ticks": []}
            if DEBUG: print(f"  [PRED] compute: {sta} skipped (no coordinates)")
            continue
        jobs.append((sta, d))
        _pending.add(sta)
    if not jobs:
        return
    if DEBUG:
        print(f"  [PRED] compute: seq={seq} mode={mode} model={model_name} "
              f"depth={depth} stations={[j[0] for j in jobs]}")

    n_first = max(1, int(first_n or len(jobs)))

    def _worker():
        try:
            from obspy.geodetics import kilometers2degrees
            taup = None
            results = {}
            done = []
            for j_, (sta, d) in enumerate(jobs):
                if seq != _seq[0]:
                    # origin/mode/model changed — a newer job owns the cache
                    if DEBUG:
                        print(f"  [PRED] worker seq={seq} stale — stopped "
                              f"after {j_}/{len(jobs)} stations")
                    return
                entry = {"windows": [], "ticks": []}
                # Infrasound predictions — computed for every station so
                # ground-coupled infrasound can be read on seismic lanes.
                if mode == "kulichkov":
                    for lbl, cmin, cmax, rgba in _KULICHKOV_WINDOWS:
                        entry["windows"].append(
                            (lbl, t0 + d / cmax, t0 + d / cmin, rgba))
                else:  # idc — single celerity tick from the distance bin
                    for lbl, rmax, c in _IDC_CELERITY_BINS:
                        if d <= rmax:
                            entry["ticks"].append((lbl, t0 + d / c))
                            break
                # Seismic: TauP + group-velocity phases (every station too —
                # air-to-ground coupling can put seismic energy on BDF lanes)
                if taup is None:
                    from .analysis.velmodel import taup_model
                    taup = taup_model(model_name)
                try:
                    arrs = taup.get_travel_times(
                        source_depth_in_km=max(0.0, depth),
                        distance_in_degree=kilometers2degrees(d),
                        phase_list=_TAUP_PHASES + list(_TAUP_UPGOING),
                    )
                    # TauP returns every ray branch (e.g. P triplications
                    # at regional distances) — keep only the earliest
                    # arrival per phase name.
                    first = {}
                    for a in arrs:
                        if a.name not in first or a.time < first[a.name]:
                            first[a.name] = a.time
                    _fold_upgoing(first)
                    _drop_same_arrival(first)
                    for name, at in first.items():
                        entry["ticks"].append((name, t0 + at))
                    if DEBUG:
                        print(f"  [PRED] taup {sta} d={d:.0f} km "
                              f"({kilometers2degrees(d):.1f}°): "
                              f"{len(arrs)} arrivals "
                              f"{sorted({a.name for a in arrs})}")
                except Exception as _te:
                    if DEBUG:
                        print(f"  [PRED] taup FAILED {sta} d={d:.0f} km: {_te}")
                for phase, v in _GV_PHASES:
                    entry["ticks"].append((phase, t0 + d / v))
                results[sta] = entry
                done.append(sta)
                # Visible lanes first, then the rest in batches — each batch
                # is drawn as it lands; scrolling never spawns new work.
                if (j_ + 1 == n_first or (j_ + 1 > n_first
                        and (j_ + 1 - n_first) % _EMIT_BATCH == 0)) \
                        and j_ + 1 < len(jobs):
                    s_ = _sigs_ref()
                    if s_:
                        s_.predicts_done.emit({"seq": seq, "results": results})
                    results = {}
                time.sleep(0)           # yield the GIL to the GUI thread
            if DEBUG:
                _nt = sum(len(r["ticks"]) for r in results.values())
                _nw = sum(len(r["windows"]) for r in results.values())
                print(f"  [PRED] worker DONE seq={seq}: {len(results)} stations, "
                      f"{_nt} ticks, {_nw} windows")
            s = _sigs_ref()
            if s:
                s.predicts_done.emit({"seq": seq, "results": results})
        except Exception as e:
            if DEBUG:
                import traceback
                print(f"  [PRED] worker FAILED: {e}")
                traceback.print_exc()
            s = _sigs_ref()
            if s:
                s.err.emit(f"Predicted arrivals failed: {e}")
                # Still emit so the pending set clears on the GUI thread
                _done = set(done)
                s.predicts_done.emit({"seq": seq, "results": {},
                                      "failed": [j[0] for j in jobs
                                                 if j[0] not in _done]})

    threading.Thread(target=_worker, daemon=True).start()


def _on_predicts_done(payload):
    """GUI-thread slot for predicts_done — merge worker results into the cache."""
    from .constants import DEBUG
    if not payload or payload.get("seq") != _seq[0]:
        if DEBUG:
            print(f"  [PRED] stale result discarded "
                  f"(got seq={payload.get('seq') if payload else None}, "
                  f"current={_seq[0]})")
        return  # stale generation — origin/mode changed since this was spawned
    res = payload.get("results", {})
    _results.update(res)
    _pending.difference_update(res.keys())
    _pending.difference_update(payload.get("failed", []))
    if DEBUG: print(f"  [PRED] results merged: +{len(res)} "
                    f"(cache={len(_results)}, pending={len(_pending)})")
    redraw_predictions()


# ── Draw ───────────────────────────────────────────────────────────────────────

def clear_predictions():
    for it in _overlay.values():
        if it is not None:
            try:
                it.set_items([])
            except RuntimeError as e:          # item deleted with its scene
                _dbg(1, f"predictions.clear_predictions swallowed: {e}")


def redraw_predictions():
    """Refresh the overlay for the lanes in the current scroll window.

    Called after every scroll/redraw (canvas hooks).  Only rebuilds two
    plain lists and repaints two items — cheap.  The first time a visible
    station is missing, ONE background job computes every uncomputed
    station (visible lanes first), so further scrolling never waits on
    TauP.
    """
    pw = _st.state.get("canvas")
    if pw is None:
        return
    if not any_phase_enabled():
        clear_predictions()
        return

    traces = _st.state["unique_traces"]
    v      = _st.state.get("scroll_pos", 0)
    n      = min(len(traces), _st.state.get("n_show", 9999))

    from .plot.canvas import contrast_color
    from . import theme
    color = contrast_color()
    # Dark-tuned window alphas wash out on white — boost in light mode
    _a_boost = 0 if theme.is_dark() else theme.PRED_WINDOW_ALPHA_BOOST_LIGHT

    from .constants import DEBUG
    if DEBUG:
        _en = sorted(p for p, on in _phase_enabled.items() if on)
        print(f"  [PRED] redraw: enabled={_en}")

    wins, ticks = [], []
    missing = []   # visible traces not yet computed → lazy compute below
    for vis_idx in range(_st.VISIBLE_LANES):
        abs_idx = v + vis_idx
        if abs_idx >= n:
            break
        tr  = traces[abs_idx]
        sta = tr.stats.station
        res = _results.get(sta)
        if res is None:
            if sta not in _pending:
                missing.append(tr)
            continue
        if DEBUG and vis_idx == 0:
            print(f"  [PRED] redraw lane0 {sta}: "
                  f"ticks={sorted({p for p, _ in res['ticks']})}")
        offset = -(vis_idx + 1)
        # Relative / Align-on-Pick: lanes are drawn at epoch − _time_shift
        # (per trace).  The cache stays absolute UTC (AutoPick, Polarization
        # read it) — shift only at draw time, same as pick markers.
        sh = getattr(tr, '_time_shift', 0.0)
        for lbl, w_t0, w_t1, rgba in res["windows"]:
            if _phase_enabled.get(lbl, False):
                wins.append((w_t0 - sh, w_t1 - sh,
                             offset - _LANE_HALF_H, offset + _LANE_HALF_H,
                             (rgba[0], rgba[1], rgba[2],
                              min(255, rgba[3] + _a_boost)), lbl))
        for phase, t in res["ticks"]:
            if _phase_enabled.get(phase, False):
                ticks.append((t - sh, offset, offset - _PRED_TICK_H, phase))

    w_item, t_item = _ensure_overlays(pw)
    w_item.set_items(wins)
    t_item.set_items(ticks, color)

    if missing:
        # one job for EVERY uncomputed station, visible lanes first
        seen = {tr.stats.station for tr in missing}
        rest = [tr for tr in traces[:n]
                if tr.stats.station not in seen
                and tr.stats.station not in _results
                and tr.stats.station not in _pending
                and not seen.add(tr.stats.station)]
        _compute_async(missing + rest, first_n=len({t.stats.station for t in missing}))


try:
    from .analysis.velmodel import add_build_listener as _abl
    _abl(_on_model_built)
except Exception as _e:
    print(f"  predictions: model build listener not registered: {_e}")
