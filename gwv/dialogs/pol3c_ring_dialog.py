# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/pol3c_ring_dialog.py — 3C Polarization Ring.

Every loaded 3-component station's P-wave polarization back-azimuth, drawn
as a panel placed around the dialog at the station's TRUE azimuth from the
active origin.  If the back-azimuths are right, every arrow points at the
centre (the origin); one that misses is a misoriented sensor, a wrong
phase, a noisy window — or the origin is wrong, which the fit sorts
out: residuals (observed − predicted) vs azimuth, fitted with
    residual = c + (Δx·cos φ − Δy·sin φ) / D
(c = network-wide orientation bias, Δ = origin shift; analysis/pol3c.py).

Dot ring    — around the centre controls: polar grid, angle = station
              azimuth from the origin (1°), radius = distance (near inside;
              log when far/near > the 'Ring log' control); each station a
              dot coloured like its panel in the predicted direction —
              warm = points at the origin.  Click a dot = click its panel.
Panel ring  — outside the dots: per-station FK-style slowness map,
              observed peak, faint predicted line, residual / SNR;
              transparency = quality; crowded stations become a group tile;
              dotted leader lines to the dots.  Click → slowness detail.
Centre      — network-wide settings, Compute, fit result and the −Δ arrow.
Right pane  — selected station's slowness map, its own window/band
              (Recompute station — saved per STA.LOC|band|phase), and
              the table: Az def checkbox per station = assoc.azdef for the
              active origin (db.set_azdef — the SAME flag the Locate dialog
              reads and writes), residual, ±σ, parameters; AutoPick for
              stations whose window came from a prediction.
"""

import math
import re

import numpy as np
from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import (QColor, QFont, QPainter, QPen, QBrush,
                           QPolygonF, QImage)
from PySide6.QtWidgets import (
    QDialog, QWidget, QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QLabel,
    QPushButton, QComboBox, QDoubleSpinBox, QCheckBox, QListWidget,
    QListWidgetItem, QSplitter, QTableWidgetItem,
)

from PySide6.QtGui import QValidator

from .. import state as _st
from .. import theme
from ..analysis import pol3c
from ..constants import dbg as _dbg

PANEL = 112                     # px — fixed panel size (never scaled)
from .autopick import FIRST_P, FIRST_P_NAMES   # one first arrival, named by distance
PHASES = [FIRST_P, "P", "Pg", "Pn", "Pb", "p"]



class _ClampSpin(QDoubleSpinBox):
    """QDoubleSpinBox that accepts any typed number and clamps it to the
    range on Enter/focus-out.  Qt's default blocks a keystroke that cannot
    start an in-range value and silently reverts out-of-range entries —
    which made e.g. Vs = 0.6 impossible and looked like the box ignoring
    input."""

    def _num(self, text):
        t = text
        if self.suffix():
            t = t.replace(self.suffix(), '')
        if self.prefix():
            t = t.replace(self.prefix(), '')
        return float(t.strip())

    def validate(self, text, pos):
        try:
            self._num(text)
            return (QValidator.State.Acceptable, text, pos)
        except ValueError:
            return super().validate(text, pos)

    def valueFromText(self, text):
        try:
            return min(self.maximum(), max(self.minimum(), self._num(text)))
        except ValueError:
            return self.value()

def _phase_names(phase):
    """Pick names that count for the ring's *phase* choice."""
    return FIRST_P_NAMES if phase == FIRST_P else (phase,)


def _first_pred(preds, phase):
    """(time, name) of the prediction used for *phase* — for First P the
    earliest P-type one — or (None, None)."""
    tn = [(preds[n], n) for n in _phase_names(phase) if preds.get(n) is not None]
    return min(tn) if tn else (None, None)
_dlg_ref = [None]


# ══════════════════════════════════════════════════════════════════════════════
# Computation (no Qt — callable offscreen)
# ══════════════════════════════════════════════════════════════════════════════

PICK_TOL = 5.0      # s — an unassociated pick this close to the prediction


def _assoc_ctx(orid) -> dict:
    """{'orid', 'assoc': {arid: {orids}}} for _pick_for."""
    amap = {}
    db = _st._db[0]
    if db is not None:
        try:
            for a in db.get_all_assoc():
                amap.setdefault(int(a['arid']), set()).add(int(a['orid']))
        except Exception as exc:
            _dbg(1, f"pol3c_ring: assoc map: {exc}")
    return {'orid': orid, 'assoc': amap}


def _pick_for(sta, loc, phase, ctx=None, t_pred=None, tol=PICK_TOL):
    """The pick of *phase* (a name, or a tuple of names — First P) at this
    station/location FOR THE ACTIVE ORIGIN: (time, arid, name) or None.

      1. a pick associated with the active ORID (nearest the prediction if
         several);
      2. else an UNassociated pick within *tol* s of the predicted time;
      3. else none.
    A pick associated with another origin is never used (another event's
    P), nor one packed for another location (BHZ10 vs loc 00)."""
    from ..datasources.wfdisc_source import split_chan_loc
    names = (phase,) if isinstance(phase, str) else tuple(phase)
    ctx = ctx or {'orid': None, 'assoc': {}}
    orid, amap = ctx.get('orid'), ctx.get('assoc') or {}
    mine, free = [], []
    for p in _st._db_picks:
        if p.get('sta') != sta or (p.get('phase') or '') not in names:
            continue
        if p.get('time') is None:
            continue
        ploc = split_chan_loc(str(p.get('chan') or ''))[1]
        if ploc and ploc != (loc or ''):
            continue
        arid = p.get('arid')
        t = float(p['time'])
        owners = amap.get(int(arid), set()) if arid is not None else set()
        cand = (abs(t - t_pred) if t_pred is not None else 0.0,
                0 if ploc else 1, t, arid,      # nearest, location-specific first
                p.get('phase') or '')
        if orid is not None and int(orid) in owners:
            mine.append(cand)
        elif not owners and t_pred is not None and abs(t - t_pred) <= tol:
            free.append(cand)
    for group in (mine, free):
        if group:
            _, _, t, arid, name = min(group)
            return (t, arid, name)
    return None


AP_BEFORE, AP_AFTER = 3.0, 5.0     # s — the ring's AutoPick search window


def autopick_window(phase, dist_km, depth, before=AP_BEFORE, after=AP_AFTER):
    """Search window for the ring's AutoPick of *phase* at *dist_km*, with
    the same physical limits as Analyze → AutoPick (autopick._guard_phase /
    _hard_window): {'time', 'before', 'after'} or {'skip': reason}.

    A crossover relabel (Pg within 2 s after Pn → 'Pn') is a skip for a
    single-phase ring — the pick would be stored under a name the ring is
    not looking for — but fine for First P (any P name counts).  For First
    P the phase picked is the earliest P-type one valid at this distance.
    The result carries 'phase': the name the pick is stored under."""
    from obspy.geodetics import kilometers2degrees
    from . import autopick as ap
    preds = ap._predict_times(dist_km)
    delta = kilometers2degrees(dist_km)
    names = _phase_names(phase)
    if phase == FIRST_P:
        tn = [(ap._valid_time(preds, n, delta, depth), n) for n in names]
        tn = [x for x in tn if x[0] is not None]
        if not tn:
            return {'skip': f"no P-type prediction at Δ {delta:.1f}°"}
        phase = min(tn)[1]
    g = ap._guard_phase(phase, preds, delta, depth)
    if 'skip' in g:
        return g
    if g['phase'] not in names:
        return {'skip': g['note']}
    phase = g['phase']
    t = g['time']
    lo, hi = ap._hard_window(phase, t, preds, delta, depth,
                             t - before, t + after)
    # near stations: grow backward to MIN_WIN (never past the hard floor)
    lo, hi = ap._extend_window(phase, t, preds, delta, depth, lo, hi)
    if hi - lo < ap.MIN_WIN:
        return {'skip': f"only {hi - lo:.1f} s to the neighbouring wave "
                        f"type — too close to pick automatically"}
    return {'time': t, 'before': t - lo, 'after': hi - t, 'phase': phase}


def _orientation(tr, epoch, default):
    """(hang, known) — metadata hang (StationXML / linked sitechan / name),
    else *default* with known=False."""
    from .polarization_dialog import _get_hang_vang
    h, _ = _get_hang_vang(tr, epoch, default_hang=float('nan'))
    if h is None or not np.isfinite(h):
        return default, False
    return float(h), True


def _cut(tr, t0, t1, fmin, fmax):
    """Filtered (zero-phase band-pass) samples of *tr* in [t0, t1]."""
    from obspy import UTCDateTime
    pad = max(2.0 / max(fmin, 0.05), 2.0)
    c = tr.copy()
    c.trim(UTCDateTime(t0 - pad), UTCDateTime(t1 + pad))
    if c.stats.npts < 10:
        return None
    c.detrend('demean')
    c.taper(0.05)
    fN = 0.5 * c.stats.sampling_rate
    c.filter('bandpass', freqmin=fmin, freqmax=min(fmax, 0.9 * fN),
             corners=4, zerophase=True)
    c.trim(UTCDateTime(t0), UTCDateTime(t1), nearest_sample=True)
    return c


MIN_F_DEFAULT = 4.0      # F ≈ 1 + SNR — below this a window is noise
# PROTOTYPE (off by default): back-azimuth from the two-signal P + Ps plane
# with the P-onset sign (pol3c.two_signal_baz).  Always computed and shown in
# a station's detail; replaces the 1-signal BAZ only when this is on.
_TWO_SIGNAL = [False]
SIGMA_MODEL_DEFAULT = 5.0  # deg — structure/site BAZ scatter, in quadrature


# ── per-station parameters (saved per STA.LOC | band | phase) ────────────────
# A network-wide pass uses the centre-control parameters; a station the
# analyst re-tunes keeps its own window/band.  Kept in state, written to the
# project's pol3c_params.json on Save Project (analysis/project.py).

def param_key(label, band_inst, phase):
    """Per-station parameters belong to the station/channel/phase — a
    window and band that suit a sensor carry over to the next event."""
    return f"{label}|{band_inst}|{phase}"


def station_params() -> dict:
    """{param_key: {before, after, fmin, fmax}} — the analyst's per-station
    overrides (live dict in state).  Keys saved by the first version of the
    ring carried the ORID in front (ORID|STA.LOC|band|phase); they are
    migrated to STA.LOC|band|phase in place (an existing new-style key
    wins)."""
    d = _st.state.setdefault('_pol3c_params', {})
    for k in [k for k in d if isinstance(k, str) and k.count('|') == 3]:
        v = d.pop(k)
        d.setdefault(k.split('|', 1)[1], v)
    return d


# ── where an arrival's azimuth came from ────────────────────────────────────
# The ring records each azimuth it writes as ONE tagged remark line on the
# arrival (db.set_arrival_remark with tag RING_TAG), BAZ first so it can
# never be cut off by the 80-character remark limit.  A stored azimuth is
# the ring's own only when that line's BAZ still equals arrival.azimuth —
# anything else (FK adopt, a hand edit, an import) wrote it since.

RING_TAG = "3C:"
_LEGACY_PREFIX = "3C polarization ring"       # first version's remark text
_BAZ_RE = re.compile(r"BAZ ?(-?\d+(?:\.\d+)?)")


def ring_remark(phase, label, band_inst, prm, vs, baz, delaz, snr, flipped):
    """The ring's remark line (≤ 80 characters, BAZ first)."""
    line = (f"{RING_TAG} BAZ{baz:.1f}+-{delaz:.1f} {phase} "
            f"{label}.{band_inst}? -{prm.get('before', 0):g}/"
            f"+{prm.get('after', 0):g}s {prm.get('fmin', 0):g}-"
            f"{prm.get('fmax', 0):g}Hz Vs{vs:g} SNR{snr:.0f}"
            f"{' +180' if flipped else ''}")
    return line[:80]


def azimuth_source(db, arrival) -> tuple:
    """(is_ring_value, description) for the azimuth stored on *arrival*
    (an arrival row dict).  is_ring_value is True only when the ring's
    remark line names the SAME value as arrival.azimuth (±0.05°)."""
    a = arrival.get('azimuth')
    ex_az = -1.0 if a is None else float(a)
    commid = arrival.get('commid')
    line = db.get_remark_line(commid, RING_TAG)
    if not line:
        full = db.get_remark(commid)
        if full.startswith(_LEGACY_PREFIX):
            line = full
    m = _BAZ_RE.search(line) if line else None
    if m is not None and ex_az >= 0 and \
            abs(float(pol3c.wrap180(float(m.group(1)) - ex_az))) <= 0.05:
        return True, "3C polarization ring"
    auth = str(arrival.get('auth') or '').strip()
    return False, (auth if auth and auth != '-' else "source not recorded")


# ── band / window search ──────────────────────────────────────────────────────
# Every station tries these bands (Hz); a band whose top is above 0.9 ×
# the station's Nyquist is skipped, so 25 is the most any station tries.
SEARCH_BANDS = [
    (0.5, 1.0), (0.8, 1.0), (0.8, 1.5), (0.5, 2.0), (0.8, 2.0), (1.0, 2.0),
    (1.0, 2.5), (1.5, 2.5), (1.0, 3.0), (1.5, 3.0), (1.2, 3.7), (1.2, 3.5),
    (1.7, 2.7), (2.0, 3.0), (2.0, 3.5), (2.0, 4.0), (2.5, 4.0), (3.0, 6.0),
    (4.0, 8.0), (1.0, 7.0), (0.7, 5.0), (0.7, 7.0), (1.0, 10.0),
    (5.0, 10.0), (6.0, 12.0),
]
SEARCH_LENGTHS = (0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0)   # s
SEARCH_LEADS = (0.0, 0.1)    # s before the pick — pick uncertainty only;
                             # more just puts pre-event noise in the window
SEARCH_MIN_PERIODS = 2.0     # window ≥ 2 periods of the band's low end
SEARCH_KEEP = 0.5            # longest window whose SNR ≥ half the band's best
SEARCH_TOP_K = 5             # BAZ spread of the K highest-SNR tries → σ
NOISE_LEN, NOISE_GAP = 5.0, 0.2   # s: noise window ends GAP before the pick
NOISE_MIN = 1.0              # s: less pre-pick data than this → no SNR


def _s_limit(dist, t_ref):
    """Latest time a P window may reach: halfway to the first S-type
    prediction (the AutoPick rule), or None if no S is predicted."""
    from obspy.geodetics import kilometers2degrees
    from . import autopick as ap
    preds = ap._predict_times(dist)
    delta = kilometers2degrees(dist)
    depth = float(_st.state.get("event_depth") or 0.0)
    # first S-type prediction AFTER the pick: near a deep-ish source the
    # fixed-velocity Lg (epicentral distance, no depth) lands before P
    ts = [t for t in (ap._valid_time(preds, n, delta, depth)
                      for n in ap._S_DIRECT) if t is not None and t > t_ref]
    return 0.5 * (t_ref + min(ts)) if ts else None


def _noise_cuts(trs, t_ref, t_end, fmin, fmax):
    """Band-passed 3C cuts over [t_ref − GAP − LEN, t_end] →
    (c0, sr, energy array Z²+H1²+H2², noise rms) or None.  The energy
    is rotation-invariant, so no orientation is needed for SNR."""
    cuts = [_cut(t, t_ref - NOISE_GAP - NOISE_LEN, t_end, fmin, fmax) for t in trs]
    if any(c is None for c in cuts) or \
            len({round(c.stats.sampling_rate, 6) for c in cuts}) != 1:
        return None
    sr = cuts[0].stats.sampling_rate
    c0 = float(cuts[0].stats.starttime)
    npts = min(c.stats.npts for c in cuts)
    en = sum(c.data[:npts].astype(float) ** 2 for c in cuts)
    i_n = int(round((t_ref - NOISE_GAP - c0) * sr))
    if i_n < NOISE_MIN * sr:
        return None
    return c0, sr, en, float(np.sqrt(np.mean(en[:i_n]))), cuts, npts


def _window_snr(trs, t_ref, t0, t1, fmin, fmax):
    """Amplitude SNR of [t0, t1]: 3C rms over the rms of the pre-pick
    noise window, same band.  None without ≥ NOISE_MIN s of noise."""
    nc = _noise_cuts(trs, t_ref, t1, fmin, fmax)
    if nc is None:
        return None
    c0, sr, en, nrms = nc[:4]
    i0, i1 = int(round((t0 - c0) * sr)), int(round((t1 - c0) * sr))
    if nrms <= 0 or i1 - i0 < 3:
        return None
    return float(np.sqrt(np.mean(en[i0:i1])) / nrms)


def station_snr(s):
    """The SNR the ring shows and gates on: signal/pre-pick noise when
    available, else the polarization F − 1 (no noise window)."""
    v = s.get('snr')
    return float(v) if v is not None else float(s['pol']['F'] - 1.0)


def _search_band_window(trs, t_ref, pol_sign, h1, h2, vs, vp, hi_limit):
    """Try SEARCH_BANDS × window lengths × leads, scored by real SNR
    (signal rms / pre-pick noise rms, same band).

    Band = the one with the highest SNR.  Window = the LONGEST in that
    band whose SNR is still ≥ SEARCH_KEEP × its best: the first cycle
    alone always has the highest SNR, but more cycles of signal give a
    steadier direction.  Returns (params, info) or (None, reason).

    info: n (tries), snr (chosen), spread (deg, circular BAZ spread of the
    SEARCH_TOP_K highest-SNR tries — how stable the answer is), top."""
    sr = trs[0].stats.sampling_rate
    fN = 0.5 * sr
    max_len = max(SEARCH_LENGTHS)
    results = []
    no_noise = False
    for fmin, fmax in SEARCH_BANDS:
        if fmax > 0.9 * fN:
            continue
        nc = _noise_cuts(trs, t_ref, t_ref + max_len, fmin, fmax)
        if nc is None:
            no_noise = True
            continue
        c0, sr_, en, nrms, cuts, npts = nc
        if nrms <= 0:
            continue
        z_all = cuts[0].data[:npts].astype(float) * pol_sign
        d1 = cuts[1].data[:npts].astype(float)
        d2 = cuts[2].data[:npts].astype(float)
        try:
            n_all, e_all = pol3c.rotate_to_ne(d1, d2, h1, h2)
        except ValueError:
            return None, "horizontal components are parallel"
        for L in SEARCH_LENGTHS:
            if L < SEARCH_MIN_PERIODS / fmin:
                continue
            for lead in SEARCH_LEADS:
                w0, w1 = t_ref - lead, t_ref - lead + L
                if hi_limit is not None and w1 > hi_limit:
                    continue
                i0 = int(round((w0 - c0) * sr_))
                i1 = int(round((w1 - c0) * sr_))
                if i0 < 0 or i1 > npts or i1 - i0 < 10:
                    continue
                o = pol3c._one(z_all[i0:i1], n_all[i0:i1], e_all[i0:i1], vs, vp)
                if o is None:
                    continue
                snr = float(np.sqrt(np.mean(en[i0:i1])) / nrms)
                results.append((snr, o['baz'],
                                dict(before=lead, after=L - lead,
                                     fmin=fmin, fmax=fmax)))
    if not results:
        return None, ("less than 1 s of data before the pick — no noise "
                      "reference" if no_noise
                      else "no band/window fits the data before S")
    results.sort(key=lambda x: -x[0])
    b_best = (results[0][2]['fmin'], results[0][2]['fmax'])
    in_band = [r for r in results if (r[2]['fmin'], r[2]['fmax']) == b_best]
    keep = [r for r in in_band if r[0] >= SEARCH_KEEP * in_band[0][0]]
    chosen = max(keep, key=lambda r: (r[2]['before'] + r[2]['after'], r[0]))
    top = results[:SEARCH_TOP_K]
    if len(top) >= 2:
        d = np.radians(pol3c.wrap180(np.array([b for _, b, _ in top]) - top[0][1]))
        R = float(np.hypot(np.mean(np.cos(d)), np.mean(np.sin(d))))
        spread = float(np.degrees(np.sqrt(max(0.0, -2.0 * np.log(max(R, 1e-12))))))
    else:
        spread = 0.0
    return chosen[2], {'n': len(results), 'snr': chosen[0],
                       'spread': spread, 'top': top}


def _analyze_group(group, phase, prm, vs, vp, picks_only, lat, lon, ctx=None):
    """Polarization of ONE 3C station with parameters *prm*
    (before, after, fmin, fmax).  Returns (station dict, None) or
    (None, (label, reason))."""
    from obspy.geodetics import gps2dist_azimuth
    from .first_motion_dialog import _polarity_sign
    from .autopick import _predict_times

    sta, net, band_inst, loc, trs, codes = group
    label = f"{net}.{sta}.{loc}" if loc else f"{net}.{sta}"
    z_tr, h1_tr, h2_tr = trs
    sac = getattr(z_tr.stats, 'sac', None) or {}
    stla, stlo = sac.get('stla'), sac.get('stlo')
    if stla in (None, -12345.0) or stlo in (None, -12345.0):
        return None, (label, "no station coordinates")
    m, esaz, baz_pred = gps2dist_azimuth(lat, lon, float(stla), float(stlo))
    dist = m / 1000.0
    t_pred, pred_name = _first_pred(_predict_times(dist), phase)
    pk = _pick_for(sta, loc, _phase_names(phase), ctx, t_pred)
    if pk is not None:
        t_ref, arid, src = pk[0], pk[1], 'pick'
        phase_used = pk[2] or pred_name or phase
    elif picks_only:
        return None, (label, f"no {phase} pick for this origin (picks only)")
    else:
        if t_pred is None:
            return None, (label, f"no {phase} prediction at {dist:.0f} km")
        t_ref, arid, src = float(t_pred), None, 'pred'
        phase_used = pred_name
    h1, k1 = _orientation(h1_tr, t_ref, 0.0 if codes[1] in 'N1' else 90.0)
    h2, k2 = _orientation(h2_tr, t_ref, 90.0 if codes[2] in 'E2' else 0.0)
    if abs(abs(((h1 - h2) + 180.0) % 360.0 - 180.0) - 90.0) > 15.0:
        # metadata says the horizontals are not ~perpendicular — wrong
        # orientation metadata, never silently replaced by a guess
        return None, (label, f"{codes[1]}/{codes[2]} azimuths {h1:.0f}°/{h2:.0f}° "
                             "not perpendicular — fix hang in Metadata")
    pol_sign = _polarity_sign(z_tr, t_ref)
    search = None
    if prm.get('search'):
        best, info = _search_band_window(trs, t_ref, pol_sign, h1, h2, vs, vp,
                                         _s_limit(dist, t_ref))
        if best is None:
            return None, (label, info)
        prm, search = best, info
    before, after, fmin, fmax = prm['before'], prm['after'], prm['fmin'], prm['fmax']
    t0, t1 = t_ref - before, t_ref + after
    cuts = [_cut(t, t0, t1, fmin, fmax) for t in trs]
    if any(c is None for c in cuts):
        return None, (label, "window outside the data")
    if len({round(c.stats.sampling_rate, 6) for c in cuts}) != 1:
        return None, (label, "components have different sample rates")
    npts = min(c.stats.npts for c in cuts)
    if npts < 10:
        return None, (label, "window too short")
    z = cuts[0].data[:npts].astype(float) * pol_sign
    d1 = cuts[1].data[:npts].astype(float)
    d2 = cuts[2].data[:npts].astype(float)
    try:
        n, e = pol3c.rotate_to_ne(d1, d2, h1, h2)
    except ValueError as exc:
        return None, (label, str(exc))
    pol = pol3c.analyze_window(z, n, e, cuts[0].stats.sampling_rate,
                               vs=vs, vp=vp, band=(fmin, fmax))
    if pol is None:
        return None, (label, "degenerate window")
    if search is not None:
        # an answer that changes with the band/window is not certain:
        # the top combinations' BAZ spread goes into σ
        pol['sigma_window'] = pol['sigma']
        pol['sigma'] = float(min(90.0, math.hypot(pol['sigma'], search['spread'])))
    sr_ = cuts[0].stats.sampling_rate
    ps = pol3c.two_signal_baz(z, n, e, sr_, int(round(before * sr_)),
                              band=(fmin, fmax))
    if _TWO_SIGNAL[0] and ps is not None:
        # prototype on: P + Ps plane axis, P-onset sign; σ stays the
        # window statistic (+ search spread) of the 1-signal estimate
        pol['baz_1sig'] = pol['baz']
        pol['baz'] = ps['baz']
        _b = math.radians(ps['baz'])
        pol['sx'] = float(pol['p'] * math.sin(_b))
        pol['sy'] = float(pol['p'] * math.cos(_b))
    snr = (search or {}).get('snr')
    if snr is None:
        snr = _window_snr(trs, t_ref, t0, t1, fmin, fmax)
    pw, ax = pol3c.slowness_map(pol['cov'], vs=vs, smax=pol3c.panel_smax(vs), n=61)
    _dbg(2, f"  [POL3C] {label} {src} az={esaz:.0f} d={dist:.0f} "
            f"baz={pol['baz']:.1f} pred={baz_pred:.1f} σ={pol['sigma']:.1f} "
            f"SNR {snr if snr is not None else float('nan'):.1f} F {pol['F']:.1f}  win -{before:g}/+{after:g} {fmin:g}-{fmax:g} Hz")
    return {
        'map': pw, 'map_ax': ax,
        'label': label, 'sta': sta, 'net': net, 'loc': loc,
        'band_inst': band_inst, 'codes': codes, 'z_tr': z_tr,
        'az': float(esaz), 'dist': dist, 'baz_pred': float(baz_pred),
        'src': src, 't_ref': t_ref, 'arid': arid, 'pol': pol,
        'orient_known': bool(k1 and k2), 'hang': (h1, h2),
        'res': float(pol3c.wrap180(pol['baz'] - baz_pred)),
        'params': dict(prm),
        'search': search,
        'snr': snr,
        'phase_used': phase_used,
        'ps': ps,
    }, None


def refit(stations, min_F, sigma_model):
    """Flags (lowF / ok / outlier / flip) + the ring fit, in place."""
    # min_F = 1 + minimum SNR (the centre control shows SNR)
    good = [s for s in stations if station_snr(s) >= min_F - 1.0]
    for s in stations:
        if station_snr(s) < min_F - 1.0:
            s['flag'], s['model'] = 'lowF', None
    fit = pol3c.fit_ring([{'az': s['az'], 'dist_km': s['dist'],
                           'res': s['res'], 'sigma': s['pol']['sigma']}
                          for s in good], sigma_model=sigma_model) if good else None
    if fit:
        for i, s in enumerate(good):
            s['flag'] = fit['flag'][i]
            s['model'] = fit['model'][i]
    return fit


def compute_ring(phase=FIRST_P, before=0.5, after=2.0, fmin=1.0, fmax=8.0,
                 vs=pol3c.VS_DEFAULT, vp=pol3c.VP_DEFAULT, picks_only=False,
                 min_F=MIN_F_DEFAULT, sigma_model=SIGMA_MODEL_DEFAULT,
                 use_saved=True, search=True):
    """Polarization of every loaded 3C station + the ring fit.

    Each station uses its saved per-station parameters (station_params,
    key STA.LOC | band | phase) when *use_saved*, else the given
    network-wide ones.  Stations with F < *min_F* (SNR below ~min_F − 1)
    are kept (drawn faded) but flagged 'lowF': a noise window's direction
    is meaningless and its analytic σ badly understates that — so they are
    never fitted, never called flips/outliers.

    Returns {'stations', 'fit', 'skipped', 'origin', 'params'} — or
    {'error': str}."""
    from .polarization_dialog import _find_3c_groups

    lat, lon = _st.state.get("event_lat"), _st.state.get("event_lon")
    if lat is None or lon is None or _st.state.get("event_time") is None:
        return {'error': "Set an origin first — the ring is centred on it."}
    orid = _st.state.get("orid")
    # search=True: each station searches SEARCH_BANDS × windows; a station
    # with its OWN saved parameters (✱) keeps them — the analyst's choice
    glob = dict(before=before, after=after, fmin=fmin, fmax=fmax,
                search=bool(search))
    saved = station_params() if use_saved else {}
    stations, skipped = [], []
    ctx = _assoc_ctx(orid)
    for group in _find_3c_groups():
        sta, net, band_inst, loc = group[0], group[1], group[2], group[3]
        label = f"{net}.{sta}.{loc}" if loc else f"{net}.{sta}"
        key = param_key(label, band_inst, phase)
        prm = saved.get(key, glob)
        st, why = _analyze_group(group, phase, prm, vs, vp, picks_only,
                                 lat, lon, ctx)
        if st is None:
            skipped.append(why)
            continue
        st['custom'] = key in saved
        stations.append(st)
    fit = refit(stations, min_F, sigma_model)
    return {'stations': stations, 'fit': fit, 'skipped': skipped,
            'origin': (float(lat), float(lon)), 'orid': orid,
            'params': dict(phase=phase, before=before, after=after, fmin=fmin,
                           fmax=fmax, vs=vs, vp=vp, picks_only=picks_only,
                           min_F=min_F, sigma_model=sigma_model,
                           search=bool(search))}


def recompute_station(res, label, band_inst, prm, save=True):
    """Re-run ONE station of result *res* with parameters *prm*; refit the
    ring.  save=True stores *prm* as that station's parameters (None →
    forget them and use the network-wide ones).  Returns the new station
    dict or None (reason in res['skipped'])."""
    from .polarization_dialog import _find_3c_groups
    P = res['params']
    lat, lon = res['origin']
    key = param_key(label, band_inst, P['phase'])
    if prm is None:
        station_params().pop(key, None)
        prm = dict(before=P['before'], after=P['after'],
                   fmin=P['fmin'], fmax=P['fmax'],
                   search=P.get('search', False))
    elif save:
        station_params()[key] = dict(prm)
    grp = next((g for g in _find_3c_groups()
                if g[2] == band_inst
                and (f"{g[1]}.{g[0]}.{g[3]}" if g[3] else f"{g[1]}.{g[0]}") == label),
               None)
    if grp is None:
        return None
    st, why = _analyze_group(grp, P['phase'], prm, P['vs'], P['vp'],
                             P['picks_only'], lat, lon,
                             _assoc_ctx(res.get('orid')))
    res['stations'] = [s for s in res['stations']
                       if not (s['label'] == label and s['band_inst'] == band_inst)]
    if st is None:
        res['skipped'].append(why)
    else:
        st['custom'] = key in station_params()
        res['stations'].append(st)
    res['fit'] = refit(res['stations'], P['min_F'], P['sigma_model'])
    return st


# ══════════════════════════════════════════════════════════════════════════════
# Drawing helpers
# ══════════════════════════════════════════════════════════════════════════════

_SORT_ROLE = int(Qt.ItemDataRole.UserRole) + 1     # primary sort key
_TIE_ROLE = int(Qt.ItemDataRole.UserRole) + 2      # tie-break: station


class _SortItem(QTableWidgetItem):
    """Sorts by its _SORT_ROLE key (number or text), ties by _TIE_ROLE."""
    def __lt__(self, other):
        a, b = self.data(_SORT_ROLE), other.data(_SORT_ROLE)
        if a is not None and b is not None and a != b:
            try:
                return a < b
            except TypeError:
                return str(a) < str(b)
        return str(self.data(_TIE_ROLE) or '') < str(other.data(_TIE_ROLE) or '')


def _sort_item(text, key, tie):
    """Table cell that sorts by *key* (number or text), ties by *tie*
    (the station) — so '+51.5°' sorts as 51.5, and equal keys keep a
    stable, alphabetical order."""
    it = _SortItem(text)
    it.setData(_SORT_ROLE, key)
    it.setData(_TIE_ROLE, tie)
    return it


def _ask(parent, title, text, buttons):
    """Ask the analyst; returns the clicked button's label (last = Cancel,
    also on Esc).  One function so tests can answer it."""
    from PySide6.QtWidgets import QMessageBox
    mb = QMessageBox(parent)
    mb.setWindowTitle(title)
    mb.setText(text)
    btns = [mb.addButton(b, QMessageBox.ButtonRole.AcceptRole if i == 0 else
                         QMessageBox.ButtonRole.RejectRole if i == len(buttons) - 1
                         else QMessageBox.ButtonRole.ActionRole)
            for i, b in enumerate(buttons)]
    mb.setEscapeButton(btns[-1])
    mb.exec()
    clicked = mb.clickedButton()
    for b, lbl in zip(btns, buttons):
        if b is clicked:
            return lbl
    return buttons[-1]


def _dir(az_deg):
    """Screen unit vector for a compass azimuth (N up, clockwise)."""
    a = math.radians(az_deg)
    return QPointF(math.sin(a), -math.cos(a))


def _col(token, alpha=1.0):
    c = theme.qcolor(token)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


def _quality_alpha(F):
    """Panel opacity from Wagner's F (≈ 1 + SNR): F ≤ 2 faint, ≥ 30 solid."""
    return float(np.clip(math.log10(max(F, 1.0)) / math.log10(30.0), 0.25, 1.0))


_LUT = {}


def _lut():
    """256×4 uint8 lookup table of the FK dialog's colormap (theme token)."""
    name = theme.get('FK_HEATMAP_COLORMAP')
    if name not in _LUT:
        import pyqtgraph as pg
        lut = pg.colormap.get(name).getLookupTable(nPts=256, alpha=True)
        _LUT[name] = np.ascontiguousarray(lut, dtype=np.uint8)
    return _LUT[name]


def _map_rgba(pw, alpha=1.0):
    """[iy, ix, 4] uint8 colours of a slowness map; NaN cells (ī > 90°,
    physically impossible) fully transparent."""
    lut = _lut()
    v = np.nan_to_num(pw, nan=0.0)
    idx = np.clip((v * 255.0).astype(int), 0, 255)
    rgba = lut[idx].copy()
    rgba[..., 3] = np.where(np.isnan(pw), 0, int(255 * alpha))
    return rgba


def _map_image(pw, alpha=1.0):
    """QImage of a slowness map (N up)."""
    rgba = np.ascontiguousarray(_map_rgba(pw, alpha)[::-1])   # row 0 = north
    h, w = rgba.shape[:2]
    img = QImage(rgba.data, w, h, 4 * w, QImage.Format.Format_RGBA8888)
    return img.copy()                                 # own the buffer


def toward_origin(s):
    """How well the station's motion points at the origin, 0…1: its
    slowness-map value in the PREDICTED direction, at its own measured
    incidence, rescaled around that slowness circle (1 = its best
    direction, 0 = its worst).  Rescaled because at steep local incidence
    the vertical motion makes the raw value high in EVERY direction; a
    flip lands near 0 (the up↔away term is reversed).  The colour of the
    station's polar-ring dot."""
    pol = s['pol']
    C = np.asarray(pol['cov'], float)
    inc = math.radians(pol['inc'])
    az = np.radians(np.arange(0.0, 360.0, 2.0) + 180.0)   # motion "away"
    m = np.stack([np.full_like(az, math.cos(inc)),
                  math.sin(inc) * np.cos(az), math.sin(inc) * np.sin(az)], -1)
    pw = np.einsum('ki,ij,kj->k', m, C, m)
    lo, hi = float(pw.min()), float(pw.max())
    if hi - lo <= 1e-12 * max(abs(hi), 1e-300):
        return 0.5                                # no directional information
    away = math.radians(s['baz_pred'] + 180.0)
    mp = np.array([math.cos(inc), math.sin(inc) * math.cos(away),
                   math.sin(inc) * math.sin(away)])
    return float(np.clip((mp @ C @ mp - lo) / (hi - lo), 0.0, 1.0))


RING_LOG_DEFAULT = 10.0   # far/near distance ratio above which the ring is log


def _nice_ticks(lo, hi, log):
    """Round-number distances (km) for the polar grid rows."""
    if log:
        out, dec = [], 10.0 ** math.floor(math.log10(max(lo, 1e-3)))
        while dec <= hi * 10:
            out += [m * dec for m in (1, 2, 5) if lo <= m * dec <= hi]
            dec *= 10
        return out
    span = max(hi - lo, 1e-6)
    step = next(st for st in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500,
                              1000, 2000, 5000) if span / st <= 6) \
        if span / 5000 <= 6 else 10 ** math.ceil(math.log10(span / 6))
    t = math.ceil(lo / step) * step
    out = []
    while t <= hi + 1e-9:
        out.append(t)
        t += step
    return out


def _arrow(p, origin, az, length, color, width=2.0, dashed=False):
    tip = origin + _dir(az) * length
    pen = QPen(color, width)
    if dashed:
        pen.setStyle(Qt.PenStyle.DashLine)
    p.setPen(pen)
    p.drawLine(origin, tip)
    d = _dir(az)
    perp = QPointF(-d.y(), d.x())
    head = QPolygonF([tip, tip - d * 8 + perp * 4, tip - d * 8 - perp * 4])
    p.setBrush(QBrush(color))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawPolygon(head)
    p.setBrush(Qt.BrushStyle.NoBrush)


# ══════════════════════════════════════════════════════════════════════════════
# Ring canvas
# ══════════════════════════════════════════════════════════════════════════════

class RingCanvas(QWidget):
    """Paints both rings around a child controls frame; panel clicks call
    on_select(stations) with one station or a group's members."""

    def __init__(self, controls: QWidget, on_select):
        super().__init__()
        self.controls = controls
        controls.setParent(self)
        self.on_select = on_select
        self.on_focus = None     # callback(sel) whenever the focus changes
        self.result = None
        self.sel = None          # set of station labels in focus, or None = all
        self.vp = pol3c.VP_DEFAULT
        self.log_ratio = RING_LOG_DEFAULT   # far/near above this → log radius
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._hits = []                       # [(QRectF, [station dicts])]
        self.setMinimumSize(780, 780)
        self._dot_pos = {}                    # label → QPointF of its ring dot
        self.setMouseTracking(True)

    # geometry --------------------------------------------------------------
    def _geom(self):
        """centre, dot ring inner/outer radius.  Everything is sized from
        the space available (small laptop screens): controls in the
        middle, the dot ring around them, the panels outside the dots."""
        W, H = self.width(), self.height()
        c = QPointF(W / 2.0, H / 2.0)
        cw, ch = self.controls.width(), self.controls.height()
        r_a = 0.5 * math.hypot(cw, ch) + 8
        room = 0.5 * min(W, H) - 6                 # to the nearest edge
        r_b = max(r_a + 36.0, room - PANEL - 12)
        return c, r_a, r_b

    @staticmethod
    def _panel_r(r_b, ang):
        """Panel-centre radius at *ang*: the square's inner edge just
        clears the dot ring (diagonal panels sit a little further out)."""
        a = math.radians(ang)
        return r_b + 8 + 0.5 * PANEL * (abs(math.sin(a)) + abs(math.cos(a)))

    def resizeEvent(self, ev):
        c = QPointF(self.width() / 2.0, self.height() / 2.0)
        self.controls.move(int(c.x() - self.controls.width() / 2),
                           int(c.y() - self.controls.height() / 2))
        super().resizeEvent(ev)

    def set_result(self, res):
        self.result = res
        self.sel = None
        self.update()

    def set_focus(self, labels):
        """Show only these stations on both rings (None = all)."""
        self.sel = set(labels) if labels else None
        self.update()
        if self.on_focus is not None:
            self.on_focus(self.sel)

    # layout of panels -------------------------------------------------------
    TIGHT = 4.0      # deg — stations this close are one co-located cluster

    def _layout(self, stations, r_in):
        """One panel per station at its TRUE azimuth where there is room.
        Co-located clusters (> 3 stations within TIGHT°) start as one group
        tile.  If the panels cannot all fit, the two closest neighbours are
        merged into a group tile, repeatedly, until every item fits with at
        most ¾ of a panel-width of displacement from its true azimuth —
        sparse directions keep individual panels, crowded sectors become
        tiles (click → member list).  Overlaps left are pushed apart along
        the ring; leader lines show each station's true azimuth."""
        w_ang = math.degrees((PANEL + 10) / r_in)
        order = sorted(range(len(stations)), key=lambda i: stations[i]['az'])
        if not order:
            return []

        def _mean(members):
            return math.degrees(math.atan2(
                sum(math.sin(math.radians(stations[i]['az'])) for i in members),
                sum(math.cos(math.radians(stations[i]['az'])) for i in members))) % 360.0

        # initial items: tight co-located clusters > 3 → tiles, else singles
        clusters, cur = [], [order[0]]
        for i in order[1:]:
            a, first = stations[i]['az'], stations[cur[0]]['az']
            if (a - stations[cur[-1]]['az']) < self.TIGHT and (a - first) <= 2 * self.TIGHT:
                cur.append(i)
            else:
                clusters.append(cur)
                cur = [i]
        clusters.append(cur)
        items = []
        for cl in clusters:
            if len(cl) > 3:
                items.append({'members': cl, 'target': _mean(cl)})
            else:
                items += [{'members': [i], 'target': stations[i]['az']} for i in cl]

        def _relax(its):
            n = len(its)
            its.sort(key=lambda it: it['target'])
            ang = [it['target'] for it in its]
            if n < 2:
                return ang
            for _ in range(500):
                moved = False
                for k in range(n):
                    j = (k + 1) % n
                    gap = (ang[j] - ang[k]) % 360.0
                    if gap < w_ang - 1e-6:
                        push = (w_ang - gap) / 2.0
                        ang[k] -= push
                        ang[j] += push
                        moved = True
                if not moved:
                    break
            return ang

        while True:
            n = len(items)
            if n * w_ang <= 360.0:
                ang = _relax(items)
                # _relax sorted *items* in place; ang is aligned with it
                disp = max(abs(float(pol3c.wrap180(a - it['target'])))
                           for it, a in zip(items, ang))
                # _relax can stop with panels still overlapping (a crowded
                # half-ring) — then merge too, never draw overlaps
                srt = sorted(a % 360.0 for a in ang)
                min_gap = min(((srt[(k + 1) % n] - srt[k]) % 360.0 or 360.0)
                              for k in range(n)) if n > 1 else 360.0
                if (disp <= 0.75 * w_ang and min_gap >= 0.98 * w_ang) or n <= 1:
                    break
            if n <= 1:
                ang = [items[0]['target']]
                break
            # merge the closest adjacent pair (circular)
            items.sort(key=lambda it: it['target'])
            gaps = [((items[(k + 1) % n]['target'] - items[k]['target']) % 360.0, k)
                    for k in range(n)]
            _, k = min(gaps)
            j = (k + 1) % n
            merged = items[k]['members'] + items[j]['members']
            new = {'members': merged, 'target': _mean(merged)}
            items = [it for m, it in enumerate(items) if m not in (k, j)] + [new]
        for it, a in zip(items, ang):
            it['ang'] = a % 360.0
        return items

    # painting --------------------------------------------------------------
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), theme.qcolor('BG_WINDOW'))
        c, r_a, r_b = self._geom()
        self._hits = []
        self._dot_pos = {}
        # compass: N/E/S/W just inside the dot ring
        p.setFont(QFont("Arial", 10, QFont.Weight.Bold))
        p.setPen(_col('FG_DIM'))
        for az, t in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            q = c + _dir(az) * (r_a - 11)
            p.drawText(QRectF(q.x() - 10, q.y() - 9, 20, 18),
                       Qt.AlignmentFlag.AlignCenter, t)
        res = self.result
        if not res or not res.get('stations'):
            p.setPen(_col('FG_DIM'))
            p.setFont(QFont("Arial", 11))
            msg = (res or {}).get('error') or "Set the phase and window, then Compute."
            p.drawText(QRectF(c.x() - 260, c.y() + self.controls.height() / 2 + 10,
                              520, 40), Qt.AlignmentFlag.AlignCenter, msg)
            p.end()
            return
        st = res['stations']
        sel = self.sel
        shown = [s for s in st if sel is None or s['label'] in sel]
        self._paint_polar(p, c, r_a, r_b, st, shown)
        # every panel stays; focus hides only OTHER stations' ring marks
        # (dots and leader lines)
        for item in self._layout(st, r_b + 8 + 0.5 * PANEL):
            self._paint_panel(p, c, r_b, item, st)
        if sel is not None:
            p.setFont(QFont("Arial", 9))
            p.setPen(_col('WARNING'))
            p.drawText(QRectF(8, 8, 460, 18), Qt.AlignmentFlag.AlignLeft,
                       f"ring marks for {len(shown)} of {len(st)} station(s) — "
                       f"click empty space or press Esc for all")
        p.end()

    def _paint_polar(self, p, c, r_a, r_b, st_all, shown):
        """Outer ring = polar grid around the origin: angle = station
        azimuth from the origin (1° grid), radius = epicentral distance
        (near inside, far outside; log when far/near > log_ratio).  Each
        station is a dot coloured like its slowness panel in the predicted
        direction (toward_origin): warm = points at the origin."""
        if r_b - r_a < 20:
            return
        dists = [s['dist'] for s in st_all]     # scale from ALL stations:
        d0, d1 = min(dists), max(dists)         # focus must not rescale
        log = d0 > 0 and d1 / d0 > self.log_ratio
        pad = 6.0

        def _r(d):
            if d1 <= d0:
                return 0.5 * (r_a + r_b)
            if log:
                f = math.log(d / d0) / math.log(d1 / d0)
            else:
                f = (d - d0) / (d1 - d0)
            return r_a + pad + f * (r_b - r_a - 2 * pad)
        # grid: a faint dot every 1° on each round-number distance row,
        # plus the inner/outer edges
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_col('BORDER'), 1))
        p.drawEllipse(c, r_a, r_a)
        p.drawEllipse(c, r_b, r_b)
        ticks = _nice_ticks(d0, d1, log)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(_col('FG_DIM', 0.35)))
        for d in ticks:
            rr = _r(d)
            for a in range(360):
                p.drawEllipse(c + _dir(a) * rr, 0.9, 0.9)
        p.setFont(QFont("Arial", 8))
        p.setPen(_col('FG_DIM'))
        last = None                              # labels along the NE diagonal,
        for d in ticks:                          # skipped where they'd collide
            rr = _r(d)
            if last is not None and rr - last < 13:
                continue
            last = rr
            q = c + _dir(45.0) * rr
            p.drawText(QRectF(q.x() + 4, q.y() - 7, 60, 14),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"{d:g} km")
        # station dots: azimuth rounded to the 1° grid; dots that would
        # overlap are nudged apart ALONG the ring
        DOT = 4.0
        placed = []                              # (QPointF) already drawn
        order = sorted(shown, key=lambda s: s['dist'])
        for s in order:
            rr = _r(s['dist'])
            a = round(s['az'])
            step = math.degrees(2.2 * DOT / max(rr, 1.0))
            for k in range(40):
                off = ((k + 1) // 2) * step * (1 if k % 2 else -1)
                q = c + _dir(a + off) * rr
                if all(math.hypot(q.x() - o.x(), q.y() - o.y()) >= 2 * DOT - 0.5
                       for o in placed):
                    break
            placed.append(q)
            self._dot_pos[s['label']] = q
            v = toward_origin(s)
            rgba = _lut()[int(np.clip(v * 255.0, 0, 255))]
            col = QColor(int(rgba[0]), int(rgba[1]), int(rgba[2]))
            low = s.get('flag') == 'lowF'
            col.setAlphaF(0.3 if low else 1.0)
            p.setBrush(QBrush(col))
            p.setPen(QPen(_col('OUTLINE', 0.4 if low else 0.9), 1))
            p.drawEllipse(q, DOT, DOT)
            self._hits.append((QRectF(q.x() - DOT, q.y() - DOT, 2 * DOT, 2 * DOT), [s]))
        p.setBrush(Qt.BrushStyle.NoBrush)
        # legend: colour bar + radius rule
        lx, ly = 8, self.height() - 64
        lut = _lut()
        for i in range(120):
            rgba = lut[int(i / 119 * 255)]
            p.setPen(QPen(QColor(int(rgba[0]), int(rgba[1]), int(rgba[2])), 1))
            p.drawLine(QPointF(lx + i, ly), QPointF(lx + i, ly + 8))
        p.setPen(_col('FG_DIM'))
        p.setFont(QFont("Arial", 8))                 # ends of the bar, above it
        p.drawText(QRectF(lx, ly - 14, 120, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                   "points away")
        p.drawText(QRectF(lx, ly - 14, 120, 12),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                   "at origin")
        p.setFont(QFont("Arial", 9))
        p.drawText(QRectF(lx, ly + 10, 250, 48),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                   f"dot ring: stations at their azimuth\n"
                   f"inside {d0:.0f} km → outside {d1:.0f} km"
                   f"{' (log)' if log else ''}\nfaded = low SNR — not fitted")

    def _paint_panel(self, p, c, r_b, item, st):
        members = [st[i] for i in item['members']]
        ctr = c + _dir(item['ang']) * self._panel_r(r_b, item['ang'])
        rect = QRectF(ctr.x() - PANEL / 2, ctr.y() - PANEL / 2, PANEL, PANEL)
        self._hits.append((rect, members))
        group = len(members) > 1
        F = 1.0 + max(station_snr(s) for s in members)
        alpha = _quality_alpha(F)
        # leader line(s) from the panel's inner edge to each member's dot
        # on the ring — only for stations shown (focus hides the others)
        a_ = math.radians(item['ang'])
        edge = ctr - _dir(item['ang']) * (0.5 * PANEL * (abs(math.sin(a_))
                                                         + abs(math.cos(a_))))
        p.setPen(QPen(_col('BORDER_SUBTLE'), 1, Qt.PenStyle.DotLine))
        for s in members:
            q = self._dot_pos.get(s['label'])
            if q is not None:
                p.drawLine(q, edge)
        flags = {s.get('flag') for s in members}
        if flags == {'lowF'}:
            alpha = 0.25
        p.setBrush(QBrush(_col('BG_PANEL', 0.35 + 0.6 * alpha)))
        p.setPen(QPen(_col('BORDER'), 1))
        p.drawRoundedRect(rect, 6, 6)
        # header
        p.setFont(QFont("Arial", 9, QFont.Weight.Bold))
        p.setPen(_col('FG_TEXT', alpha))
        if group:
            head = f"×{len(members)}  {members[0]['net']}.{members[0]['sta'][:4]}…"
        else:
            s0 = members[0]
            head = f"{s0['sta']}{('.' + s0['loc']) if s0['loc'] else ''}"
        p.drawText(QRectF(rect.x() + 4, rect.y() + 2, PANEL - 8, 14),
                   Qt.AlignmentFlag.AlignLeft, head)
        p.setFont(QFont("Arial", 8))
        p.setPen(_col('FG_DIM', alpha))
        tag = f"{item['ang']:.0f}°" if group else f"{members[0]['az']:.0f}°"
        if not group and members[0]['src'] == 'pred':
            tag += " pred"
        elif not group and (self.result or {}).get('params', {}).get('phase') == FIRST_P:
            tag = f"{members[0].get('phase_used') or ''} {tag}".strip()
        p.drawText(QRectF(rect.x() + 4, rect.y() + 2, PANEL - 8, 14),
                   Qt.AlignmentFlag.AlignRight, tag)
        # FK-style slowness map (N up, slowness vector → source): the
        # bright peak should sit on the side of the panel facing the centre
        mc = QPointF(ctr.x(), ctr.y() + 1)
        R = 39
        ax = members[0]['map_ax']
        smax = float(ax[-1])
        if group:
            pw = np.nanmean(np.stack([s['map'] for s in members]), axis=0)
        else:
            pw = members[0]['map']
        img_alpha = 0.3 if flags == {'lowF'} else 0.25 + 0.75 * alpha
        p.drawImage(QRectF(mc.x() - R, mc.y() - R, 2 * R, 2 * R),
                    _map_image(pw, img_alpha))

        def _xy(sx, sy):
            return QPointF(mc.x() + sx / smax * R, mc.y() - sy / smax * R)
        # 1/Vp circle (P cannot be slower), cross-hair, predicted direction
        vp_r = (1.0 / self.vp) / smax * R
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_col('FG_DIM', 0.6), 1, Qt.PenStyle.DashLine))
        if vp_r <= R * 1.42:                 # only while it fits the panel
            p.drawEllipse(mc, vp_r, vp_r)
        p.setPen(QPen(_col('FG_DIM', 0.35), 1))
        p.drawLine(QPointF(mc.x() - R, mc.y()), QPointF(mc.x() + R, mc.y()))
        p.drawLine(QPointF(mc.x(), mc.y() - R), QPointF(mc.x(), mc.y() + R))
        palette = theme.array_trace_palette()
        for k, s in enumerate(members):
            pol = s['pol']
            if not group:
                p.setPen(QPen(_col('FG_TEXT', 0.55), 1, Qt.PenStyle.DashLine))
                p.drawLine(mc, mc + _dir(s['baz_pred']) * R)
            pk = _xy(pol['sx'], pol['sy'])
            if group:
                col = QColor(palette[k % len(palette)])
                col.setAlphaF(0.35 if s.get('flag') == 'lowF' else 1.0)
                p.setPen(QPen(_col('OUTLINE'), 1))
                p.setBrush(QBrush(col))
                p.drawEllipse(pk, 3.5, 3.5)
                continue
            mcol = (_col('FG_DIM', 0.5) if s.get('flag') == 'lowF'
                    else _col('FG_TEXT'))
            p.setPen(QPen(mcol, 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(pk, 5, 5)
            p.drawLine(pk + QPointF(-8, 0), pk + QPointF(-5, 0))
            p.drawLine(pk + QPointF(5, 0), pk + QPointF(8, 0))
            p.drawLine(pk + QPointF(0, -8), pk + QPointF(0, -5))
            p.drawLine(pk + QPointF(0, 5), pk + QPointF(0, 8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        # footer
        p.setFont(QFont("Arial", 8))
        p.setPen(_col('FG_TEXT', alpha))
        if group:
            rs = [s['res'] for s in members if s.get('flag') not in ('flip', 'lowF')]
            n_low = sum(1 for s in members if s.get('flag') == 'lowF')
            foot = (f"res {min(rs):+.0f}…{max(rs):+.0f}°" if rs else "none fitted")
            if n_low:
                foot += f" · {n_low} low SNR"
        else:
            s0 = members[0]
            if s0.get('flag') == 'lowF':
                foot = f"Low SNR ({station_snr(s0):.1f}) — not fitted"
            elif s0.get('flag') == 'flip':
                foot = (f"FLIP {s0['res']:+.0f}→"
                        f"{float(pol3c.wrap180(s0['res'] + 180)):+.0f}°")
            else:
                foot = f"{s0['res']:+.1f}°  SNR {station_snr(s0):.0f}"
        p.drawText(QRectF(rect.x() + 2, rect.bottom() - 15, PANEL - 4, 13),
                   Qt.AlignmentFlag.AlignCenter, foot)

    def mousePressEvent(self, ev):
        pos = ev.position()
        for rect, members in reversed(self._hits):
            if rect.contains(pos):
                labels = {s['label'] for s in members}
                if self.sel is not None and labels >= self.sel:
                    self.set_focus(None)          # same panel again → all
                else:
                    self.set_focus(labels)
                    self.on_select(members)
                return
        if self.sel is not None and not self.controls.geometry().contains(pos.toPoint()):
            self.set_focus(None)                  # empty space → all
        super().mousePressEvent(ev)

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Escape and self.sel is not None:
            self.set_focus(None)
            return
        super().keyPressEvent(ev)


class ShiftArrow(QWidget):
    """Centre: the −Δ correction arrow (toward the true origin) with its
    1-σ ellipse, auto-scaled."""

    def __init__(self):
        super().__init__()
        self.fit = None
        self.setFixedSize(84, 84)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QPointF(42, 42)
        p.setPen(QPen(_col('BORDER'), 1))
        p.drawEllipse(c, 40, 40)
        f = self.fit
        if not f or not np.isfinite(f.get('dx', np.nan)):
            p.end()
            return
        ex, ny = f['corr_x'], f['corr_y']
        mag = math.hypot(ex, ny)
        span = max(mag + 2 * max(f['sdx'], f['sdy']), 0.5)
        k = 34.0 / span
        col = _col('FG_DIM') if f['underdetermined'] else _col('SUCCESS')
        p.setPen(QPen(col, 1, Qt.PenStyle.DotLine))
        tip = QPointF(c.x() + ex * k, c.y() - ny * k)
        p.drawEllipse(tip, max(1.5, f['sdx'] * k), max(1.5, f['sdy'] * k))
        if mag * k > 3:
            az = math.degrees(math.atan2(ex, ny))
            _arrow(p, c, az, mag * k, col, 2.0)
        else:
            p.setBrush(QBrush(col))
            p.drawEllipse(c, 3, 3)
        p.end()


# ══════════════════════════════════════════════════════════════════════════════
# Dialog
# ══════════════════════════════════════════════════════════════════════════════

def _style():
    # scoped to this dialog's own widgets — a blanket QWidget rule would
    # override the app's checkbox / list styling
    return (f"QDialog {{ background:{theme.get('BG_WINDOW')}; "
            f"color:{theme.get('FG_TEXT')}; }}"
            f"QFrame#ctl QLabel, QCheckBox, QLabel#info {{ "
            f"color:{theme.get('FG_TEXT')}; }}"
            f"QListWidget {{ background:{theme.get('BG_TABLE')}; "
            f"color:{theme.get('FG_TEXT')}; }}"
            f"QFrame#ctl {{ background:{theme.get('BG_PANEL')}; "
            f"border:1px solid {theme.get('BORDER')}; border-radius:8px; }}"
            f"QDoubleSpinBox, QComboBox {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.get('FG_TEXT')}; border:none; padding:1px 3px; }}"
            f"QPushButton {{ background:{theme.get('BG_INPUT')}; "
            f"color:{theme.get('FG_TEXT')}; border:1px solid "
            f"{theme.get('BORDER')}; padding:3px 8px; }}"
            f"QPushButton:disabled {{ color:{theme.get('FG_DISABLED')}; }}"
            f"QPushButton#compute {{ background:{theme.get('SUCCESS')}; "
            f"color:{theme.fg_for(theme.get('SUCCESS'))}; }}")


def pol3c_ring_dialog():
    """Analyze → 3C Polarization Ring…"""
    if _dlg_ref[0] is not None:
        try:
            _dlg_ref[0].raise_()
            _dlg_ref[0].activateWindow()
            return
        except RuntimeError:
            _dlg_ref[0] = None

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("3C Polarization Ring")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    _dlg_ref[0] = dlg
    dlg.finished.connect(lambda *_: _dlg_ref.__setitem__(0, None))
    try:
        from ..plot.export import install_capture
        install_capture(dlg, "pol3c_ring")
    except Exception as e:
        _dbg(1, f"pol3c_ring: capture hook: {e}")

    # ── centre controls ──────────────────────────────────────────────────────
    ctl = QFrame()
    ctl.setObjectName("ctl")
    ctl.setFixedSize(262, 336)
    g = QGridLayout(ctl)
    g.setContentsMargins(8, 6, 8, 6)
    g.setVerticalSpacing(3)
    small = QFont("Arial", 10)

    def _spin(v, lo, hi, step, dec, suffix=""):
        sb = _ClampSpin()
        sb.setRange(lo, hi)
        sb.setSingleStep(step)
        sb.setDecimals(dec)
        sb.setValue(v)
        sb.setSuffix(suffix)
        sb.setFont(small)
        return sb

    phase_cb = QComboBox()
    phase_cb.addItems(PHASES)
    phase_cb.setFont(small)
    phase_cb.setToolTip(
        "First P: each station's first P arrival under whatever name it\n"
        "has at that distance — Pg, Pn, Pb, or P where P is a separate\n"
        "arrival (beyond ~15°).\n"
        "The others: only picks/predictions of that one phase.")
    picks_only = QCheckBox("picks only")
    picks_only.setFont(small)
    picks_only.setToolTip("Unchecked: stations without a pick of the phase\n"
                          "use the predicted time (panel labelled 'pred').")
    before = _spin(0.5, 0.0, 30.0, 0.1, 1, " s")
    after = _spin(2.0, 0.2, 60.0, 0.5, 1, " s")
    fmin = _spin(1.0, 0.1, 20.0, 0.5, 1, " Hz")
    fmax = _spin(8.0, 0.2, 40.0, 0.5, 1, " Hz")
    # Near-surface velocities: sediment sites (e.g. Mississippi Embayment,
    # Vs ~0.4–0.8 km/s) need values far below bedrock — the old 1.0 / 3.0
    # floors made them impossible to enter.
    vs = _spin(pol3c.VS_DEFAULT, 0.1, 5.0, 0.05, 2, "")
    vp = _spin(pol3c.VP_DEFAULT, 0.3, 9.0, 0.1, 2, "")
    vs.setToolTip("Near-surface S velocity (km/s) for the Wiechert\n"
                  "free-surface correction p = sin(ī/2)/Vs.\n"
                  "Use the velocity right under the sensor: ~3.3 on hard rock,\n"
                  "~0.4–0.8 on thick sediments (e.g. Mississippi Embayment) —\n"
                  "too high a value makes every P look near-vertical\n"
                  "(tiny slowness, 'infinite' apparent velocity).")
    vp.setToolTip("Near-surface P velocity (km/s): p > 1/Vp is impossible\n"
                  "for P — flagged.  ~6 on hard rock, ~1.6–2.0 on sediments.")
    min_snr = _spin(MIN_F_DEFAULT - 1.0, 0.5, 100.0, 0.5, 1, "")
    min_snr.setToolTip("Minimum signal-to-noise ratio for a station to enter the\n"
                       "fit.  Below it the window is mostly noise: the panel is\n"
                       "drawn faded, 'Low SNR — not fitted'.")

    def _l(t):
        lb = QLabel(t)
        lb.setFont(small)
        lb.setStyleSheet(f"color:{theme.get('FG_DIM')}; background:transparent;")
        return lb
    g.addWidget(_l("Phase"), 0, 0)
    g.addWidget(phase_cb, 0, 1)
    g.addWidget(picks_only, 0, 2, 1, 2)
    g.addWidget(_l("Window −"), 1, 0)
    g.addWidget(before, 1, 1)
    g.addWidget(_l("+"), 1, 2)
    g.addWidget(after, 1, 3)
    g.addWidget(_l("Band"), 2, 0)
    g.addWidget(fmin, 2, 1)
    g.addWidget(_l("–"), 2, 2)
    g.addWidget(fmax, 2, 3)
    g.addWidget(_l("Vs"), 3, 0)
    g.addWidget(vs, 3, 1)
    g.addWidget(_l("Vp"), 3, 2)
    g.addWidget(vp, 3, 3)
    compute_btn = QPushButton("Compute")
    compute_btn.setObjectName("compute")
    g.addWidget(_l("min SNR"), 4, 0)
    g.addWidget(min_snr, 4, 1)
    sig_m = _spin(SIGMA_MODEL_DEFAULT, 0.0, 30.0, 1.0, 1, "°")
    sig_m.setToolTip("Model error added in quadrature to each station's σ:\n"
                     "back-azimuth scatter from lateral structure and site\n"
                     "effects that the window statistics cannot see.")
    g.addWidget(_l("σ model"), 4, 2)
    g.addWidget(sig_m, 4, 3)
    search_cb = QCheckBox("Search bands && windows")
    search_cb.setFont(small)
    search_cb.setChecked(True)
    search_cb.setToolTip(
        "Checked: every station picks its own band and window.  Up to\n"
        f"{len(SEARCH_BANDS)} bands (none above 0.9 × Nyquist) × window lengths,\n"
        "starting at the pick (≤ 0.1 s before), ending before halfway to S.\n"
        f"SNR = signal rms / rms of the {NOISE_LEN:g} s before the pick, same band.\n"
        "Keeps the highest-SNR band, then the LONGEST window there whose\n"
        "SNR is still ≥ half its best.  The BAZ spread of the\n"
        f"{SEARCH_TOP_K} highest-SNR tries is added to σ.\n"
        "Unchecked: the Window and Band above, the same for every station.\n"
        "Either way a station's own parameters (✱) win.")

    def _search_toggled(on):
        for w_ in (before, after, fmin, fmax):
            w_.setEnabled(not on)
    search_cb.toggled.connect(_search_toggled)
    _search_toggled(True)
    g.addWidget(search_cb, 5, 0, 1, 4)
    ps_cb = QCheckBox("P+Ps subspace (prototype)")
    ps_cb.setFont(small)
    ps_cb.setChecked(_TWO_SIGNAL[0])
    ps_cb.setToolTip(
        "PROTOTYPE — for sediment sites where P arrives nearly vertically.\n"
        "Back-azimuth axis from the plane of the P and the sediment-base\n"
        "P-to-S conversion (the weakest 3C eigenvector = transverse), and\n"
        "the direction from the P onset only (first half period, up ↔ away)\n"
        "instead of the whole window.  Ridgely 2026-12-26: flips 14 → 8,\n"
        "within 45° 29 → 34 of 45 (1–8 Hz).  Unchecked = unchanged method.\n"
        "Click Compute after changing.")

    def _ps_toggled(on):
        _TWO_SIGNAL[0] = bool(on)
        status.setText("P+Ps subspace " + ("ON" if on else "off")
                       + " — click Compute to apply.")
    ps_cb.toggled.connect(_ps_toggled)
    g.addWidget(ps_cb, 6, 0, 1, 4)
    ring_log = _spin(RING_LOG_DEFAULT, 1.5, 1000.0, 1.0, 1, "×")
    ring_log.setToolTip("Outer ring radius = distance: straight-line, or\n"
                        "logarithmic when the farthest station is more than\n"
                        "this many times farther than the closest.")
    g.addWidget(_l("Ring log if far/near >"), 7, 0, 1, 2)
    g.addWidget(ring_log, 7, 2, 1, 2)
    g.addWidget(compute_btn, 8, 0, 1, 4)
    fit_row = QHBoxLayout()
    shift_w = ShiftArrow()
    fit_lbl = QLabel("")
    fit_lbl.setFont(QFont("Arial", 9))
    fit_lbl.setWordWrap(True)
    fit_lbl.setStyleSheet("background:transparent;")
    fit_row.addWidget(shift_w)
    fit_row.addWidget(fit_lbl, 1)
    g.addLayout(fit_row, 9, 0, 1, 4)
    status = QLabel("")
    status.setFont(QFont("Arial", 9))
    status.setWordWrap(True)
    status.setStyleSheet(f"color:{theme.get('FG_DIM')}; background:transparent;")
    g.addWidget(status, 10, 0, 1, 4)

    # ── detail pane (right) ──────────────────────────────────────────────────
    import pyqtgraph as pg
    detail = QWidget()
    dl = QVBoxLayout(detail)
    dl.setContentsMargins(6, 6, 6, 6)
    member_list = QListWidget()
    member_list.setMaximumHeight(110)
    member_list.hide()
    plot = pg.PlotWidget()
    plot.setBackground(theme.get('BG_CANVAS'))
    plot.setAspectLocked(True)
    plot.showGrid(x=True, y=True, alpha=0.2)
    plot.setLabel('bottom', "Sx (s/km)")
    plot.setLabel('left', "Sy (s/km)")
    for ax in ('bottom', 'left'):
        plot.getAxis(ax).enableAutoSIPrefix(False)
    info = QLabel("Click a panel for its slowness-plane detail.")
    info.setObjectName("info")
    info.setFont(QFont("Arial", 10))
    info.setWordWrap(True)
    info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    # selected station's own parameters
    tune = QWidget()
    tg = QGridLayout(tune)
    tg.setContentsMargins(0, 2, 0, 2)
    tg.setVerticalSpacing(2)
    t_before = _spin(0.5, 0.0, 30.0, 0.1, 1, " s")
    t_after = _spin(2.0, 0.2, 60.0, 0.5, 1, " s")
    t_fmin = _spin(1.0, 0.1, 20.0, 0.5, 1, " Hz")
    t_fmax = _spin(8.0, 0.2, 40.0, 0.5, 1, " Hz")
    t_title = _l("This station:")
    tg.addWidget(t_title, 0, 0, 1, 4)
    tg.addWidget(_l("Window −"), 1, 0)
    tg.addWidget(t_before, 1, 1)
    tg.addWidget(_l("+"), 1, 2)
    tg.addWidget(t_after, 1, 3)
    tg.addWidget(_l("Band"), 2, 0)
    tg.addWidget(t_fmin, 2, 1)
    tg.addWidget(_l("–"), 2, 2)
    tg.addWidget(t_fmax, 2, 3)
    recomp_btn = QPushButton("Recompute station")
    recomp_btn.setToolTip("Re-run just this station with these parameters and\n"
                          "keep them for it (saved with the project).")
    reset_btn = QPushButton("Use network settings")
    reset_btn.setToolTip("Forget this station's own parameters.")
    tg.addWidget(recomp_btn, 3, 0, 1, 2)
    tg.addWidget(reset_btn, 3, 2, 1, 2)
    tune.hide()

    # per-station table: Az def = assoc.azdef for the active origin
    from PySide6.QtWidgets import QTableWidget, QHeaderView
    tbl_note = _l("")
    tbl_note.setWordWrap(True)
    only_sel = QCheckBox("Show only selected")
    only_sel.setFont(QFont("Arial", 10))
    only_sel.setToolTip("When a panel or tile is selected, list only its\n"
                        "station(s); everything shows again when the\n"
                        "selection is cleared (Esc / click empty space).")
    az_tbl = QTableWidget(0, 5)
    az_tbl.setHorizontalHeaderLabels(["Az def", "Station", "Residual", "± σ",
                                      "Window · band"])
    for c_, tip in enumerate((
            "Checked = this station's back-azimuth defines the location of\n"
            "the active origin (assoc.azdef = 'd' — the same flag as Locate's\n"
            "'Az def').  '—' = no pick of the phase or no active ORID.\n"
            "Click a header to sort; click again to reverse.",
            "NET.STA.LOC and band/instrument code (? = the 3 components).\n"
            "Red = outlier, amber = flip, grey = low SNR.",
            "Observed − predicted back-azimuth (degrees).  Near 0 = the\n"
            "station points at the origin; near ±180 = flipped.",
            "1-σ uncertainty of the station's back-azimuth (degrees): window\n"
            "statistics, plus the band/window spread when Search is on.\n"
            "The σ model is added separately in the fit.",
            "Window around the pick (−before / +after, s) and band-pass (Hz).\n"
            "With First P it starts with the phase used (P, Pn, Pg or Pb).\n"
            "'auto' = chosen by Search bands & windows; ✱ = this station's\n"
            "own saved parameters (Recompute station).")):
        az_tbl.horizontalHeaderItem(c_).setToolTip(tip)
    az_tbl.verticalHeader().setVisible(False)
    # click a column header to sort (again to reverse); default Station A→Z
    az_tbl.horizontalHeader().setSortIndicator(1, Qt.SortOrder.AscendingOrder)
    az_tbl.horizontalHeader().setSortIndicatorShown(True)
    az_tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    az_tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    az_tbl.setFont(QFont("Arial", 10))
    hh = az_tbl.horizontalHeader()
    hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    hh.setStretchLastSection(True)
    az_tbl.setStyleSheet(
        f"QTableWidget {{ background:{theme.get('BG_TABLE')}; "
        f"color:{theme.get('FG_TEXT')}; gridline-color:{theme.get('BORDER')}; }}"
        f"QHeaderView::section {{ background:{theme.get('BG_PANEL')}; "
        f"color:{theme.get('FG_DIM')}; border:none; padding:2px 4px; }}"
        # selected rows stay visible when the table does not have keyboard
        # focus (after a panel click the ring has it)
        f"QTableWidget::item:selected {{ background:{theme.get('ACCENT')}; "
        f"color:{theme.fg_for(theme.get('ACCENT'))}; }}")
    autopick_btn = QPushButton("AutoPick unpicked stations")
    autopick_btn.setToolTip(
        "Run AutoPick for the phase on stations whose window came from the\n"
        "predicted time (no pick), associate the picks to the active origin,\n"
        "then Compute again — those stations can then be made azimuth\n"
        "defining.  Picks are stored as 'AutoPick' — review them.")
    autopick_btn.setEnabled(False)

    dl.addWidget(member_list)
    dl.addWidget(plot, 3)
    dl.addWidget(info)
    dl.addWidget(tune)
    dl.addWidget(tbl_note)
    dl.addWidget(only_sel)
    dl.addWidget(az_tbl, 4)
    dl.addWidget(autopick_btn)
    plot.setMinimumHeight(220)
    detail.setMinimumWidth(360)

    def _show_station(s):
        pol = s['pol']
        cur['st'] = s
        prm = s.get('params') or {}
        for sp, k in ((t_before, 'before'), (t_after, 'after'),
                      (t_fmin, 'fmin'), (t_fmax, 'fmax')):
            sp.blockSignals(True)
            sp.setValue(float(prm.get(k, sp.value())))
            sp.blockSignals(False)
        t_title.setText(f"This station: {s['label']}.{s['band_inst']}?"
                        + ("  (own parameters ✱)" if s.get('custom') else ""))
        tune.show()
        plot.clear()
        _rvs = (state['res'] or {}).get('params', {}).get('vs', vs.value())
        pw, ax = pol3c.slowness_map(pol['cov'], vs=_rvs,
                                    smax=pol3c.panel_smax(_rvs), n=121)
        # RGBA (transparent outside the physical disk); ImageItem is [x, y]
        img = pg.ImageItem(np.ascontiguousarray(_map_rgba(pw).transpose(1, 0, 2)))
        sm = float(ax[-1])
        img.setRect(QRectF(-sm, -sm, 2 * sm, 2 * sm))
        plot.addItem(img)
        plot.setRange(xRange=(-sm, sm), yRange=(-sm, sm), padding=0.02)
        vpv = vp.value()
        for r_, sty in ((1.0 / vpv, Qt.PenStyle.DashLine),):
            th = np.linspace(0, 2 * np.pi, 181)
            plot.plot(r_ * np.sin(th), r_ * np.cos(th),
                      pen=pg.mkPen(theme.get('FG_DIM'), style=sty))
        if pol['points']:
            b = np.radians([q[0] for q in pol['points']])
            pp = np.array([q[1] for q in pol['points']])
            rc = np.clip([q[2] for q in pol['points']], 0, 1)
            brushes = []
            for r in rc:
                qc = QColor(theme.get('ACCENT_LIGHT'))
                qc.setAlpha(int(60 + 180 * r))       # opacity = rectilinearity
                brushes.append(pg.mkBrush(qc))
            plot.addItem(pg.ScatterPlotItem(pp * np.sin(b), pp * np.cos(b), size=7,
                                            brush=brushes, pen=None))
        rp = max(0.05, pol['p'] * 1.3)
        bp = math.radians(s['baz_pred'])
        plot.plot([0, rp * math.sin(bp)], [0, rp * math.cos(bp)],
                  pen=pg.mkPen(theme.get('FG_DIM'), style=Qt.PenStyle.DashLine))
        plot.addItem(pg.ScatterPlotItem([pol['sx']], [pol['sy']], size=13,
                                        symbol='star',
                                        brush=pg.mkBrush(theme.get('WARNING')),
                                        pen=pg.mkPen(theme.get('FG_TEXT'))))
        flag = s.get('flag', 'ok')
        orient = "metadata" if s['orient_known'] else "ASSUMED (no metadata)"
        info.setText(
            f"<b>{s['label']}.{s['band_inst']}?</b> — {flag.upper() if flag != 'ok' else 'ok'}<br>"
            f"{s['dist']:.0f} km, azimuth {s['az']:.1f}° from origin<br>"
            f"window: {'pick' if s['src'] == 'pick' else 'PREDICTED'} "
            f"{s.get('phase_used') or (state['res'] or {}).get('params', {}).get('phase', '')} "
            f"−{prm.get('before', 0):g}/+{prm.get('after', 0):g} s, "
            f"{prm.get('fmin', 0):g}–{prm.get('fmax', 0):g} Hz"
            f"{' (own ✱)' if s.get('custom') else ''}<br>"
            + (f"auto: highest-SNR band, longest window ≥ half its best SNR "
               f"({s['search']['n']} tries); "
               f"top {len(s['search']['top'])} BAZ spread "
               f"{s['search']['spread']:.1f}° (window σ "
               f"{pol.get('sigma_window', pol['sigma']):.1f}°)<br>"
               if s.get('search') else "")
            + f"BAZ {pol['baz']:.1f}° ± {pol['sigma']:.1f}° (pred {s['baz_pred']:.1f}°, "
            f"residual {s['res']:+.1f}°)<br>"
            f"ī {pol['inc']:.0f}°  p {pol['p']:.3f} s/km"
            f"{'' if pol['p_ok'] else '  (> 1/Vp!)'}<br>"
            f"rectilinearity {pol['rect']:.2f}  SNR {station_snr(s):.1f} "
            f"(signal / {NOISE_LEN:g} s pre-pick noise)  F {pol['F']:.1f}<br>"
            f"orientation: {orient} ({s['hang'][0]:.0f}°/{s['hang'][1]:.0f}°)"
            + ((f"<br>P+Ps plane (prototype): BAZ {s['ps']['baz']:.1f}° "
                f"(res {float(pol3c.wrap180(s['ps']['baz'] - s['baz_pred'])):+.1f}°), "
                f"λ2/λ3 {s['ps']['l23']:.1f}, {s['ps']['n_sig']} signal(s), "
                f"axis from {s['ps']['axis_src']}, sign from P onset "
                f"(c {s['ps']['c_p']:+.2f})"
                + (f"  · 1-signal BAZ {pol['baz_1sig']:.1f}°" if 'baz_1sig' in pol else ""))
               if s.get('ps') else ""))

    def _on_select(members):
        if len(members) == 1:
            member_list.hide()
            _show_station(members[0])
            return
        # populate without firing _member_chosen: a tile click focuses ALL
        # its members; only picking a row narrows the rings to one station
        member_list.blockSignals(True)
        member_list.clear()
        for s in members:
            it = QListWidgetItem(f"{s['label']}  {s['az']:.0f}°  res {s['res']:+.1f}°"
                                 f"  SNR {station_snr(s):.0f}  {s.get('flag', '')}")
            it.setData(Qt.ItemDataRole.UserRole, s)
            member_list.addItem(it)
        member_list.setCurrentRow(-1)
        member_list.blockSignals(False)
        member_list.show()
        _show_station(members[0])

    def _member_chosen(it, _prev):
        if not it:
            return
        s = it.data(Qt.ItemDataRole.UserRole)
        _show_station(s)
        canvas.set_focus({s['label']})     # tile stays; outer ring → this one
    member_list.currentItemChanged.connect(_member_chosen)

    cur = {'st': None}
    canvas = RingCanvas(ctl, _on_select)

    def _ring_log(v):
        canvas.log_ratio = float(v)
        canvas.update()
    ring_log.valueChanged.connect(_ring_log)
    split = QSplitter()
    split.addWidget(canvas)
    split.addWidget(detail)
    split.setStretchFactor(0, 1)
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(split)
    dlg.setStyleSheet(_style())
    dlg.resize(1260, 880)
    split.setSizes([860, 400])

    # ── actions ──────────────────────────────────────────────────────────────
    state = {'res': None}

    def _show_fit(r):
        st = r['stations']
        f = r['fit'] or {}
        shift_w.fit = f
        shift_w.update()
        if not f:
            txt = "no station above min SNR — nothing fitted"
        elif np.isfinite(f.get('c', np.nan)):
            txt = (f"c = {f['c']:+.1f}° ± {f['sc']:.1f}<br>"
                   f"move origin {math.hypot(f['corr_x'], f['corr_y']):.1f} km "
                   f"(E {f['corr_x']:+.1f} ± {f['sdx']:.1f}, "
                   f"N {f['corr_y']:+.1f} ± {f['sdy']:.1f})<br>"
                   f"ρ(c,Δ) {f['rho_max']:.2f} · {f['n_used']} used")
        else:
            txt = ""
        if f.get('underdetermined'):
            txt += (f"<br><span style='color:{theme.get('WARNING')}'>"
                    f"underdetermined: {'; '.join(f.get('reasons', []))}</span>")
        fit_lbl.setText(txt)
        n_flip = sum(1 for s in st if s.get('flag') == 'flip')
        n_out = sum(1 for s in st if s.get('flag') == 'outlier')
        n_low = sum(1 for s in st if s.get('flag') == 'lowF')
        msg = f"{len(st)} station(s)"
        if n_low:
            msg += f" · {n_low} low SNR"
        if n_out:
            msg += f" · {n_out} outlier(s)"
        if n_flip:
            msg += f" · {n_flip} flip(s)"
        if r['skipped']:
            msg += f" · {len(r['skipped'])} skipped"
            status.setToolTip("\n".join(f"{a}: {b}" for a, b in r['skipped']))
        status.setText(msg)
        return msg

    # ── the Az def table ──────────────────────────────────────────────────────
    tbl_busy = [False]

    def _fill_table():
        r = state['res']
        tbl_busy[0] = True
        az_tbl.setSortingEnabled(False)       # rows must not move while filling
        az_tbl.setRowCount(0)
        if not r or not r.get('stations'):
            tbl_busy[0] = False
            autopick_btn.setEnabled(False)
            return
        orid = r.get('orid')
        db = _st._db[0]
        flags = {}
        if orid is not None and db is not None:
            try:
                flags = db.get_azdef_flags(int(orid))
            except Exception as exc:
                _dbg(1, f"pol3c_ring: azdef lookup: {exc}")
        tbl_note.setText(
            "Origin changed — Compute again before marking azimuths."
            if state.get('stale') else
            "Az def: checked = this back-azimuth defines the location of "
            f"ORID {orid} (same flag as Locate's 'Az def')." if orid is not None
            else "No ORID for the active origin — load or accept an origin "
                 "to mark azimuths defining.")
        rows = sorted(r['stations'], key=lambda s: (s['label'], s['band_inst']))
        az_tbl.setRowCount(len(rows))
        colors = {'outlier': theme.get('DANGER'), 'flip': theme.get('WARNING'),
                  'lowF': theme.get('FG_DIM')}
        for i, s in enumerate(rows):
            pol, prm = s['pol'], s.get('params') or {}
            name = f"{s['label']}.{s['band_inst']}?"
            can = (orid is not None and db is not None and s.get('arid')
                   and not state.get('stale'))
            # Az def sorts checked → unchecked → not markable, by the state
            # at fill time: ticking a box never makes its row jump
            is_def = bool(can) and flags.get(int(s['arid'])) == 'd'
            cb = _sort_item("", 0 if is_def else 1 if can else 2, name)
            cb.setData(Qt.ItemDataRole.UserRole, (s['label'], s['band_inst']))
            if can:
                cb.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                            | Qt.ItemFlag.ItemIsUserCheckable)
                cb.setCheckState(Qt.CheckState.Checked
                                 if flags.get(int(s['arid'])) == 'd'
                                 else Qt.CheckState.Unchecked)
            else:
                cb.setFlags(Qt.ItemFlag.ItemIsSelectable)
                cb.setText("—")
                cb.setToolTip(f"No {r['params']['phase']} pick at this station — "
                              "pick it (or use AutoPick below), then Compute."
                              if not s.get('arid') else "No active ORID.")
            fl = s.get('flag', 'ok')
            label = _sort_item(name, name, name)
            resid = _sort_item(f"{s['res']:+.1f}°", float(s['res']), name)
            sig = _sort_item(f"±{pol['sigma']:.1f}°", float(pol['sigma']), name)
            par_txt = ((f"{s.get('phase_used')} · "
                        if r['params']['phase'] == FIRST_P and s.get('phase_used')
                        else "")
                       + ("auto " if s.get('search') else "")
                       + f"−{prm.get('before', 0):g}/+{prm.get('after', 0):g} s · "
                       f"{prm.get('fmin', 0):g}–{prm.get('fmax', 0):g} Hz"
                       + ("  ✱" if s.get('custom') else ""))
            par = _sort_item(par_txt, par_txt, name)
            tip = {'outlier': "outlier: > 3σ off the network fit",
                   'flip': "flip: points away from the source (|residual| > 90°)",
                   'lowF': f"low SNR ({station_snr(s):.1f}) — mostly noise",
                   }.get(fl, f"SNR {station_snr(s):.0f}")
            for it in (label, resid, sig, par):
                if fl in colors:
                    it.setForeground(QColor(colors[fl]))
                it.setToolTip(tip)
            for c_, it in enumerate((cb, label, resid, sig, par)):
                az_tbl.setItem(i, c_, it)
        az_tbl.setSortingEnabled(True)        # re-sorts by the chosen column
        tbl_busy[0] = False
        autopick_btn.setEnabled(any(s['src'] == 'pred' for s in r['stations'])
                                and orid is not None
                                and not state.get('stale'))
        _sync_table()

    def _station_of(item):
        key = az_tbl.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        r = state['res']
        return next((s for s in (r or {}).get('stations', [])
                     if (s['label'], s['band_inst']) == tuple(key)), None)

    def _write_defining(s, defining):
        """Az def checkbox → arrival.azimuth / delaz (+ a remark saying where
        it came from) and assoc.azdef / azres for the active origin.
        Returns False if nothing was written (the box is then reset)."""
        db = _st._db[0]
        r = state['res'] or {}
        orid = r.get('orid')
        if db is None or orid is None or not s.get('arid') or state.get('stale'):
            return False
        arid = int(s['arid'])
        P = r.get('params', {})
        warn = ""
        try:
            if not defining:
                db.set_azdef(arid, int(orid), False)
            else:
                pol = s['pol']
                baz, res_ = pol['baz'], s['res']
                flipped = False
                # by the residual, not the flag: a low-SNR station is
                # flagged 'lowF', never 'flip', but can still point away
                if abs(float(res_)) > pol3c.FLIP_DEG:
                    ans = _ask(dlg, "Flipped station",
                               f"{s['label']}'s back-azimuth {baz:.1f}° points AWAY "
                               f"from the origin (residual {res_:+.0f}°) — a "
                               f"reversed Z, swapped horizontals or not a P "
                               f"window.\n\nWhich value should define the "
                               f"location?",
                               ["+180°", "Raw", "Cancel"])
                    if ans == "Cancel":
                        return False
                    if ans == "+180°":
                        baz = (baz + 180.0) % 360.0
                        res_ = float(pol3c.wrap180(res_ + 180.0))
                        flipped = True
                delaz = float(math.hypot(pol['sigma'], P.get('sigma_model', 0.0)))
                ex = db.get_arrival(arid) or {}
                a_ = ex.get('azimuth')
                ex_az = -1.0 if a_ is None else float(a_)   # 0.0° is a value
                write_az = True
                if ex_az >= 0:
                    ours, src = azimuth_source(db, ex)
                    # not the ring's own value → ask, even when it is close
                    # to the new one: replacing it also replaces its source
                    if not ours:
                        ans = _ask(dlg, "Replace stored azimuth?",
                                   f"{s['label']} already has an azimuth of "
                                   f"{ex_az:.1f}° ({src})."
                                   f"\n\nReplace it with {baz:.1f}° from this "
                                   f"polarization?",
                                   ["Replace", "Keep existing", "Cancel"])
                        if ans == "Cancel":
                            return False
                        if ans == "Keep existing":
                            write_az = False
                            res_ = float(pol3c.wrap180(ex_az - s['baz_pred']))
                if write_az:
                    db.update_arrival(arid, {'azimuth': round(baz, 1),
                                             'delaz': round(delaz, 1)})
                    db.set_arrival_remark(arid, ring_remark(
                        s.get('phase_used') or P.get('phase', ''),
                        s['label'], s['band_inst'],
                        s.get('params') or {}, P.get('vs', 0), round(baz, 1),
                        delaz, station_snr(s), flipped), tag=RING_TAG)
                db.set_azdef(arid, int(orid), True, azres=res_)
                if s.get('flag') == 'outlier':
                    warn = "⚠ outlier (> 3σ off the network fit) — "
                elif s.get('flag') == 'lowF':
                    warn = "⚠ low SNR (mostly noise) — "
        except Exception as exc:
            print(f"  [POL3C] az def {s['label']}: {exc}")
            return False
        from ..signals import _sigs_ref
        sg_ = _sigs_ref()
        if sg_:
            sg_.arrivals_changed.emit()
        status.setText(f"{warn}{s['label']}: azimuth "
                       f"{'defining' if defining else 'not defining'} for ORID {orid}")
        return True

    def _tbl_changed(item):
        if tbl_busy[0] or item.column() != 0:
            return
        if not item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return
        s = _station_of(item)
        if s is None:
            return
        on = item.checkState() == Qt.CheckState.Checked
        if not _write_defining(s, on):
            tbl_busy[0] = True                 # cancelled / not written: undo
            item.setCheckState(Qt.CheckState.Unchecked if on
                               else Qt.CheckState.Checked)
            tbl_busy[0] = False
    az_tbl.itemChanged.connect(_tbl_changed)

    # ── table follows the ring focus: highlight (+ optional filter) ───────────
    sync_busy = [False]

    def _sync_table(*_):
        """Select and scroll to the focused station rows (a tile selects all
        its members); with 'Show only selected' ticked, hide the others.
        Row changes made here never re-focus the ring (sync_busy), so a
        tile's group focus is not narrowed to one member."""
        from PySide6.QtCore import QItemSelectionModel
        sel = canvas.sel
        sync_busy[0] = True
        try:
            az_tbl.clearSelection()
            first = None
            for i in range(az_tbl.rowCount()):
                it = az_tbl.item(i, 0)
                key = it.data(Qt.ItemDataRole.UserRole) if it is not None else None
                hit = bool(sel) and key is not None and key[0] in sel
                az_tbl.setRowHidden(i, bool(only_sel.isChecked() and sel
                                            and not hit))
                if hit:
                    az_tbl.selectionModel().select(
                        az_tbl.model().index(i, 0),
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows)
                    if first is None:
                        first = i
            if first is not None:
                az_tbl.setCurrentCell(first, 1,
                                      QItemSelectionModel.SelectionFlag.NoUpdate)
                az_tbl.scrollToItem(az_tbl.item(first, 1))
        finally:
            sync_busy[0] = False

    canvas.on_focus = _sync_table
    only_sel.toggled.connect(_sync_table)
    az_tbl.horizontalHeader().sortIndicatorChanged.connect(
        lambda *_: az_tbl.scrollToItem(az_tbl.currentItem())
        if az_tbl.currentItem() is not None else None)

    def _tbl_row(row, _col=None, prev_row=None, _prev_col=None):
        """Current row changed — by mouse click OR ↑/↓: focus that station
        (rings + map + this-station parameters)."""
        if sync_busy[0] or tbl_busy[0] or row < 0 or row == prev_row:
            return
        it = az_tbl.item(row, 0)
        s = _station_of(it) if it is not None else None
        if s is None:
            return
        canvas.set_focus({s['label']})
        member_list.hide()
        _show_station(s)
    az_tbl.currentCellChanged.connect(_tbl_row)
    # clicking the row that is already current re-focuses it (e.g. after Esc)
    az_tbl.itemClicked.connect(lambda it: _tbl_row(it.row()))

    from PySide6.QtCore import QObject, QEvent

    class _SpaceToggles(QObject):
        """Space toggles the current row's Az def box whatever column has
        focus — ↑/↓ to move, Space to mark."""
        def eventFilter(self, obj, ev):
            if ev.type() == QEvent.Type.KeyPress and ev.key() == Qt.Key.Key_Space:
                row = az_tbl.currentRow()
                it = az_tbl.item(row, 0) if row >= 0 else None
                if it is not None and it.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    it.setCheckState(Qt.CheckState.Unchecked
                                     if it.checkState() == Qt.CheckState.Checked
                                     else Qt.CheckState.Checked)
                return True                  # never let Space do anything else
            return False
    _space_filter = _SpaceToggles(az_tbl)
    az_tbl.installEventFilter(_space_filter)

    # ── network-wide compute ──────────────────────────────────────────────────
    def _compute():
        from ..plot.canvas import set_status
        if not search_cb.isChecked() and fmax.value() <= fmin.value():
            status.setText("Band: high must exceed low.")
            return
        canvas.vp = vp.value()
        r = compute_ring(phase_cb.currentText(), before.value(), after.value(),
                         fmin.value(), fmax.value(), vs.value(), vp.value(),
                         picks_only.isChecked(), min_snr.value() + 1.0,
                         sig_m.value(), search=search_cb.isChecked())
        state['res'] = r
        state['stale'] = False
        canvas.set_result(r)
        tune.hide()
        cur['st'] = None
        if r.get('error'):
            status.setText(r['error'])
            fit_lbl.setText("")
            shift_w.fit = None
            shift_w.update()
            _fill_table()
            return
        msg = _show_fit(r)
        _fill_table()
        set_status(f"[3C Ring] {msg}")

    # ── one station, its own parameters ───────────────────────────────────────
    def _recompute_station(prm):
        s = cur['st']
        r = state['res']
        if s is None or not r:
            return
        was_def = False
        orid = r.get('orid')
        if orid is not None and s.get('arid') and _st._db[0] is not None:
            was_def = _st._db[0].get_azdef_flags(int(orid)).get(int(s['arid'])) == 'd'
        new = recompute_station(r, s['label'], s['band_inst'], prm)
        canvas.result = r
        canvas.update()
        _show_fit(r)
        if new is None:
            status.setText(f"{s['label']}: {r['skipped'][-1][1]}")
            tune.hide()
        else:
            if was_def:                       # keep the stored azimuth current
                _write_defining(new, True)
            _show_station(new)
            canvas.set_focus({new['label']})
        _fill_table()

    recomp_btn.clicked.connect(lambda: _recompute_station(dict(
        before=t_before.value(), after=t_after.value(),
        fmin=t_fmin.value(), fmax=t_fmax.value()))
        if t_fmax.value() > t_fmin.value() else status.setText(
            "Band: high must exceed low."))
    reset_btn.clicked.connect(lambda: _recompute_station(None))

    # ── AutoPick the stations whose window came from a prediction ────────────
    def _autopick_unpicked():
        r = state['res']
        db = _st._db[0]
        if not r or db is None or r.get('orid') is None:
            return
        if state.get('stale'):
            # the result's ORID is the old origin's — never associate to it
            status.setText("Origin changed — Compute again before AutoPick.")
            return
        from .autopick import _pick_phase, K_MAD_DEFAULT, AUTH as AP_AUTH
        from ..picks import arrival_chan
        phase = r['params']['phase']
        depth = float(_st.state.get("event_depth") or 0.0)
        n_ok, n_fail, not_here = 0, 0, []
        for s in r['stations']:
            if s['src'] != 'pred':
                continue
            # the SAME physical limits as Analyze → AutoPick
            w = autopick_window(phase, s['dist'], depth)
            if 'skip' in w:
                not_here.append(f"{s['label']}: {w['skip']}")
                continue
            ph_ = w.get('phase', phase)          # First P → Pg/Pn/P by distance
            res_ = _pick_phase(s['z_tr'], w['time'], K_MAD_DEFAULT,
                               w['before'], w['after'])
            if 'time' not in res_:
                n_fail += 1
                print(f"  [POL3C] AutoPick no pick {s['label']}: "
                      f"{res_.get('error', 'no onset')}")
                continue
            try:
                arid = db.add_pick(
                    sta=s['sta'], chan=arrival_chan(s['z_tr']),
                    time_epoch=round(res_['time'], 3), phase=ph_,
                    uncertainty=round(res_['deltim'], 3),
                    snr=round(res_['snr'], 3), auth=AP_AUTH,
                    filt=f"BP {res_['band'][0]:g}-{res_['band'][1]:g} Hz",
                    state='d', loc=s['loc'] or '')
                # timedef 'n': an unreviewed AutoPick time must not move
                # the origin; it is associated only so its azimuth can be
                # made defining (Locate leaves it unchecked)
                db.associate(arid=arid, orid=int(r['orid']), phase=ph_,
                             sta=s['sta'], timedef='n')
                n_ok += 1
            except Exception as exc:
                print(f"  [POL3C] AutoPick store {s['label']}: {exc}")
                n_fail += 1
        try:
            from ..picks import load_db_picks
            load_db_picks()
        except Exception as exc:
            _dbg(1, f"pol3c_ring: pick refresh: {exc}")
        from ..signals import _sigs_ref
        sg_ = _sigs_ref()
        if sg_:
            sg_.arrivals_changed.emit()
        _compute()
        for m in not_here:
            print(f"  [POL3C] AutoPick skipped {m}")
        status.setText(f"AutoPick: {n_ok} picked, {n_fail} no clear onset"
                       + (f", {len(not_here)} not expected at that distance"
                          if not_here else "")
                       + " — review the new picks")
        if not_here:
            status.setToolTip("\n".join(not_here))
    autopick_btn.clicked.connect(_autopick_unpicked)

    compute_btn.clicked.connect(_compute)

    def _origin_changed():
        if state['res'] is not None:
            # the table's ORID is now the old one — no ticks until Compute
            state['stale'] = True
            _fill_table()
            status.setText("Origin changed — Compute again.")
    from ..signals import _sigs_ref, connect_until_closed
    sigs = _sigs_ref()
    if sigs is not None:
        connect_until_closed(dlg, sigs.origin_changed, _origin_changed)

    def _restyle(*_):
        dlg.setStyleSheet(_style())
        plot.setBackground(theme.get('BG_CANVAS'))
        canvas.update()
        shift_w.update()
    connect_until_closed(dlg, theme.bus.changed, _restyle)

    dlg.show()
    return dlg
