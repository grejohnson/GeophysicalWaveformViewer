# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/autopick.py — AutoPick: batch multi-band STA/LTA + AIC picker.

For the active origin, every in-scope station × phase gets:

  1. a 600 s phase-relative pre-arrival noise window (min 60 s; if even
     that is unavailable, degrade to a fixed STA/LTA threshold),
  2. a filter bank (0.5-1.5, 1-3, 2-4, 3-6, 4-8, 6-9 Hz, each band
     capped at 0.8·Nyquist), zero-phase,
  3. per band: classic STA/LTA characteristic function; adaptive
     threshold = median + k·MAD of the CF over the noise window; every
     run above threshold is a candidate onset,
  4. per candidate: AIC (Maeda) onset refinement, then a real-SNR check:
     signal rms (SNR_SIG_LEN after the onset) / pre-onset noise rms
     (SNR_NOISE_LEN ending SNR_NOISE_GAP before it), same band — the 3C
     ring's definition.  Below min SNR → dropped.  The winner across all
     bands maximises SNR·exp(−|t − t_pred|/PRED_TAU) — near the
     prediction, not merely the biggest peak in the window,
  5. an arrival row (auth='AutoPick', snr = real SNR, deltim) and an
     assoc row (arid→orid, phase, timeres vs the model prediction).
     By default assocs go to a new same-hypocenter 'AutoPick' origin so
     bulletin origins keep a clean pedigree for Compare Bulletins; the
     scope dialog can opt into associating to the loaded origin instead.

Pressure sensors (SEED instrument code 'D': BDF, HDF, hydrophones) are
picked ONLY for pressure phases (infrasound I…, hydroacoustic T); with
none selected they are skipped outright.

Scope: the loaded origin × selected-or-all stations × the phases chosen
in the up-front scope dialog (seeded from the enabled phase gates) — or,
for multi-event datasets, ALL loaded (non-AutoPick) origins, each matched
to the trace(s) whose time span contains its origin time.  The dialog can
also bulk-delete existing bulletin picks by auth as a pre-pass.
Analyst picks (auth != 'AutoPick') are never touched; GWV's own prior
AutoPick rows are skipped or updated in place per the dialog toggle.

Physical guardrails (PHASE_MAX_DEG and friends, AutoPick only — the 3C
ring's AutoPick goes through the same _guard_phase / _hard_window):
  • Pg/Pb/Sb ≤ 10°, Sg/Lg ≤ 30°, Pn/Sn ≤ 18° (and only if first),
    Rg ≤ 3° from sources ≤ 10 km deep;
  • pP/sP/pS only ≥ 3 s after P (S) — a shallow source's depth phase
    is the same onset;
  • Pg and Pn (Lg and Sn) predicted < 2 s apart are one onset, picked
    once and labelled with the phase predicted first;
  • a P-type search window ends halfway to the first S-type prediction,
    an S-type one starts halfway from the first P-type one, and Pg behind
    Pn starts halfway from Pn — selected or not.
"""

import numpy as np
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QPushButton, QCheckBox, QDoubleSpinBox, QRadioButton, QWidget,
    QMessageBox, QScrollArea, QComboBox,
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from obspy import UTCDateTime

from .. import state as _st
from .. import theme

AUTH = 'AutoPick'

# ── Picker configuration (module constants — one global k, no station tuning) ─
BANDS         = [(0.5, 1.5), (1.0, 3.0), (2.0, 4.0),
                 (3.0, 6.0), (4.0, 8.0), (6.0, 9.0),
                 (8.0, 16.0)]   # Hz — top band for local micro-events;
                                # capped at 0.8·Nyquist per channel
NYQ_FRAC      = 0.8      # cap band top at 0.8·Nyquist
NOISE_WIN     = 600.0    # s of pre-arrival noise (phase-relative)
MIN_NOISE     = 60.0     # s — below this, degrade to fixed threshold
SEARCH_BEFORE = 5.0      # s search window opens before prediction
SEARCH_AFTER  = 5.0      # s search window closes after prediction
                         # (was −15/+45: the picker grabbed noise bursts
                         # and late Lg coda; widen per run in the dialog)
# Phase bookkeeping (2026-10-31, after Shawville: Lg/Sn landed on the P onset,
# Pn was picked where it arrives after Pg):
_SAME_PHASE   = {'Lg': 'Sg', 'Sg': 'Lg'}          # Lg ≡ Sg in GWV — naming only
# "First P": one pick per station — the earliest P-type arrival valid at
# that distance, stored under its own name (Pg / Pn / Pb / P).  Shared with
# the 3C Polarization Ring.
FIRST_P       = "First P"
FIRST_P_NAMES = ('P', 'Pn', 'Pg', 'Pb')
# "First S": the earliest S-type arrival AFTER the first P (the fixed-
# velocity Lg can land before P near a deep source).  The crustal direct S
# (TauP 'S' inside CRUSTAL_S_MAX_DEG) is Sg ≡ Lg — stored as 'Lg' with
# TauP's depth-aware time.
FIRST_S       = "First S"
FIRST_S_NAMES = ('S', 'Sn', 'Lg', 'Sb')
CRUSTAL_S_MAX_DEG = 10.0
_HEAD_WAVE_VS = {'Pn': ('Pg',), 'Sn': ('Sg', 'Lg')}  # head wave only if it is first
MERGE_PRED    = 1.0      # s: phases predicted this close are one onset — pick once
MIN_HALF      = 2.5      # s: window never narrower than ±this (picker needs ≥5 s)
SAME_ONSET    = 0.5      # s: two picks this close are one onset — keep one label
STA_LEN       = 1.0      # s
LTA_LEN       = 30.0     # s
K_MAD_DEFAULT = 8.0      # threshold = median + k·MAD (dimensionless)
FIXED_THRESH  = 4.0      # STA/LTA fallback when noise window degenerate
AIC_PRE       = 3.0      # s before trigger fed to AIC
AIC_POST      = 1.0      # s after trigger fed to AIC
DELTIM_MIN    = 0.05     # s
DELTIM_MAX    = 1.0      # s
MIN_WIN       = 5.0      # s: _pick_phase needs a search window this long
MIN_SNR_DEFAULT = 2.0    # real SNR (rms after / rms before onset) to keep a pick
SNR_SIG_LEN   = 2.0      # s of signal after the onset
SNR_NOISE_LEN = 5.0      # s of noise before the onset (3C ring: NOISE_LEN)
SNR_NOISE_GAP = 0.2      # s gap between noise window and onset (3C ring)
PRED_TAU      = 2.0      # s: prediction prior — candidates score
                         #    SNR·exp(−|t − t_pred|/PRED_TAU)
MAX_RUNS      = 12       # threshold runs examined per band (nearest first)


# ── Physical guardrails (AutoPick only — analyst picks are the analyst's
#    call).  A phase is picked automatically only where it can be observed;
#    edit the numbers here.  TauP body waves (P, S, PcP, PKP, …) need no
#    entry: TauP returns them only where their rays exist.  Head waves and
#    the fixed group-velocity phases have no such limit, hence this table.
PHASE_MAX_DEG = {
    'Pg': 10.0, 'Pb': 10.0, 'Sb': 10.0,   # crustal: first arrival inside
                                          # the crossover, later beyond it
    'Sg': 30.0, 'Lg': 30.0,               # one phase in GWV (Lg ≡ Sg)
    'Pn': 18.0, 'Sn': 18.0,               # head waves (also: only if first)
    'Rg': 3.0,                            # short-period Rayleigh, local
}
RG_MAX_DEPTH  = 10.0     # km: Rg only from shallow sources
DEPTH_PHASE_MIN_SEP = 3.0  # s: pP/sP/pS closer than this to P (S) = same onset
CROSSOVER_SEP = 2.0      # s: Pg/Pn (Lg/Sn) predicted this close are one
                         #    onset — picked once, labelled with the phase
                         #    predicted FIRST
_CROSSOVER    = {'Pg': 'Pn', 'Pn': 'Pg', 'Sg': 'Sn', 'Lg': 'Sn', 'Sn': 'Lg'}
_DEPTH_PHASES = {'pP': 'P', 'sP': 'P', 'pS': 'S', 'sS': 'S'}
_P_DIRECT     = ('P', 'Pn', 'Pg', 'Pb')
_S_DIRECT     = ('S', 'Sn', 'Sg', 'Lg', 'Sb')


def _in_range(phase: str, delta: float, depth: float):
    """Reason the phase can't be observed at *delta*° / *depth* km, or None."""
    mx = PHASE_MAX_DEG.get(phase)
    if mx is not None and delta > mx:
        return f"{phase} not expected beyond {mx:g}° (Δ {delta:.1f}°)"
    if phase == 'Rg' and depth > RG_MAX_DEPTH:
        return (f"Rg needs a source ≤ {RG_MAX_DEPTH:g} km deep "
                f"(depth {depth:g} km)")
    return None


def _valid_time(preds: dict, phase: str, delta: float, depth: float):
    t = preds.get(phase)
    return t if t is not None and _in_range(phase, delta, depth) is None else None


def _first_of(preds: dict, names, delta: float, depth: float):
    ts = [t for t in (_valid_time(preds, n, delta, depth) for n in names)
          if t is not None]
    return min(ts) if ts else None


def _resolve_first(phases, preds, delta, depth):
    """Replace the FIRST_P / FIRST_S pseudo-phases in *phases* by the real
    phase name at this distance.  Returns (phases, preds, notes): *preds*
    is a copy when the crustal direct S is stored as Lg (its time =
    TauP's depth-aware S); notes = [(pseudo, reason)] for nothing found."""
    phs, notes = list(phases), []
    if FIRST_P in phs:
        tn = [(_valid_time(preds, n_, delta, depth), n_) for n_ in FIRST_P_NAMES]
        tn = [x for x in tn if x[0] is not None]
        i_ = phs.index(FIRST_P)
        phs[i_:i_ + 1] = [min(tn)[1]] if tn else []
        if not tn:
            notes.append((FIRST_P, 'no P-type prediction here'))
    if FIRST_S in phs:
        tp = _first_of(preds, _P_DIRECT, delta, depth)
        # inside CRUSTAL_S_MAX_DEG TauP's 'S' (when not an Sn duplicate) is
        # the crustal direct S — depth-aware, so it replaces the fixed-
        # velocity Lg estimate (epicentral distance only)
        t_crust = (_valid_time(preds, 'S', delta, depth)
                   if delta < CRUSTAL_S_MAX_DEG else None)
        names = [n_ for n_ in FIRST_S_NAMES
                 if not (n_ == 'Lg' and t_crust is not None)]
        tn = [(_valid_time(preds, n_, delta, depth), n_) for n_ in names]
        tn = [x for x in tn if x[0] is not None and (tp is None or x[0] > tp)]
        i_ = phs.index(FIRST_S)
        if tn:
            t_s, n_s = min(tn)
            if n_s == 'S' and delta < CRUSTAL_S_MAX_DEG:
                # crustal direct S = Sg ≡ Lg: store as Lg, depth-aware time
                preds = dict(preds)
                preds['Lg'] = t_s
                preds.pop('S', None)
                n_s = 'Lg'
            phs[i_:i_ + 1] = [n_s]
        else:
            phs[i_:i_ + 1] = []
            notes.append((FIRST_S, 'no S-type prediction after P'))
    return phs, preds, notes


def _wave_type(name: str):
    """'P' or 'S' by the last leg of the phase name; None for surface /
    hydroacoustic phases (Rg, LQ, LR, T) and ANY infrasound name (I, Iw,
    Is, It — 'Is' ends in "s" but is not an S wave)."""
    if name.startswith('I'):
        return None
    if name in ('Pg', 'Pn', 'Pb'):
        return 'P'
    if name in ('Sg', 'Sn', 'Lg', 'Sb'):
        return 'S'
    n = name.replace('diff', '')
    c = n[-1:].upper()
    return c if c in ('P', 'S') and name not in ('Rg', 'LQ', 'LR', 'T', 'I') else None


def _pressure_phase(name: str) -> bool:
    """Phases a pressure sensor can record: infrasound (I, Iw, Is, It, …)
    and hydroacoustic T.  Everything else is seismic."""
    return name.startswith('I') or name == 'T'


def _guard_phase(phase: str, preds: dict, delta: float, depth: float) -> dict:
    """Can *phase* be AutoPicked here?  {'phase', 'time'[, 'note']} — the
    label may change near the crossover (first-predicted name wins) — or
    {'skip': reason}."""
    t = preds.get(phase)
    if t is None:
        from .. import predictions as _pred
        twins = [n for n in _pred.SAME_ARRIVAL.get(phase, ())
                 if preds.get(n) is not None]
        if twins:
            first = FIRST_S if _wave_type(phase) == 'S' else FIRST_P
            return {'skip': f"{phase} is the same arrival as "
                            f"{'/'.join(twins)} at Δ {delta:.1f}° — select "
                            f"{'/'.join(twins)} or {first}"}
        return {'skip': f"no {phase} prediction at Δ {delta:.1f}°"}
    why = _in_range(phase, delta, depth)
    if why:
        return {'skip': why}
    ref = _DEPTH_PHASES.get(phase)
    if ref:
        t_ref = _first_of(preds, _P_DIRECT if ref == 'P' else _S_DIRECT,
                          delta, depth)
        if t_ref is not None and t - t_ref < DEPTH_PHASE_MIN_SEP:
            return {'skip': f"{phase} within {DEPTH_PHASE_MIN_SEP:g} s of "
                            f"{ref} (shallow source) — same onset"}
    partner = _CROSSOVER.get(phase)
    if partner:
        tp = _valid_time(preds, partner, delta, depth)
        if tp is not None and tp < t and t - tp < CROSSOVER_SEP:
            return {'phase': partner, 'time': tp,
                    'note': f"{phase} and {partner} within "
                            f"{CROSSOVER_SEP:g} s — one onset, labelled "
                            f"{partner} (predicted first)"}
    return {'phase': phase, 'time': t}


def _hard_window(phase: str, t: float, preds: dict, delta: float,
                 depth: float, lo: float, hi: float) -> tuple:
    """Clip a search window [lo, hi] so it cannot reach another wave type:
    a P-type window ends halfway to the first S-type prediction, an S-type
    window starts halfway from the first P-type one, and a crustal phase
    arriving after its head wave (Pg behind Pn) starts halfway from it —
    whether or not those phases were selected."""
    wt = _wave_type(phase)
    if wt == 'P':
        ts = _first_of(preds, _S_DIRECT, delta, depth)
        if ts is not None and ts > t:
            hi = min(hi, 0.5 * (t + ts))
    elif wt == 'S':
        tp = _first_of(preds, _P_DIRECT, delta, depth)
        if tp is not None and tp < t:
            lo = max(lo, 0.5 * (tp + t))
    partner = _CROSSOVER.get(phase)
    if partner:
        tq = _valid_time(preds, partner, delta, depth)
        if tq is not None and tq < t:
            lo = max(lo, 0.5 * (tq + t))
    return lo, hi


def _extend_window(phase: str, t: float, preds: dict, delta: float,
                   depth: float, lo: float, hi: float) -> tuple:
    """A window clipped shorter than MIN_WIN grows BACKWARD toward
    hi − MIN_WIN, but never below its hard floor (_hard_window with no
    lower bound — e.g. halfway back to Pn for Pg behind Pn).  The end (hi)
    is never moved: it is what keeps a P window off S.  The caller skips
    the phase only if the result is still shorter than MIN_WIN."""
    if hi - lo >= MIN_WIN:
        return lo, hi
    floor, _ = _hard_window(phase, t, preds, delta, depth, float('-inf'), hi)
    return max(floor, min(lo, hi - MIN_WIN)), hi


# ── Synchronous per-station predictions ───────────────────────────────────────

def _predict_times(dist_km: float) -> dict:
    """{phase: abs_epoch_time} for one station — earliest TauP arrival per
    phase plus group-velocity phases. Synchronous (blocking) version of
    predictions._compute_async, same model/phase lists."""
    from .. import predictions as _pred
    from obspy.geodetics import kilometers2degrees

    t0    = float(_st.state["event_time"])
    depth = float(_st.state.get("event_depth") or 0.0)
    model_name = _pred.get_model()
    from ..analysis.velmodel import taup_model
    taup = taup_model(model_name)      # shared cache; local models resolve too

    out = {}
    try:
        arrs = taup.get_travel_times(
            source_depth_in_km=max(0.0, depth),
            distance_in_degree=kilometers2degrees(dist_km),
            phase_list=_pred._TAUP_PHASES + list(_pred._TAUP_UPGOING),
        )
        for a in arrs:   # keep earliest branch per phase name
            t = t0 + a.time
            if a.name not in out or t < out[a.name]:
                out[a.name] = t
        # Local distances: fold TauP's upgoing 'p'/'s' into Pg/P/S —
        # below ~0.5° TauP returns no P/Pg/S at all, which silently
        # produced zero picks on local clusters.
        _pred._fold_upgoing(out)
        _pred._drop_same_arrival(out)
    except Exception as e:
        print(f"  [AUTOPICK] taup failed d={dist_km:.0f} km: {e}")
    for phase, v in _pred._GV_PHASES:
        out[phase] = t0 + dist_km / v
    return out


def _phase_universe() -> list:
    """Ordered phase list offered in the scope dialog: TauP then GV phases."""
    from .. import predictions as _pred
    seen, out = set(), []
    for p in list(_pred._TAUP_PHASES) + [ph for ph, _ in _pred._GV_PHASES]:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


# ── Core picker ────────────────────────────────────────────────────────────────

def _pick_phase(tr, t_pred: float, k_mad: float,
                search_before: float = SEARCH_BEFORE,
                search_after: float = SEARCH_AFTER,
                min_snr: float = MIN_SNR_DEFAULT):
    """Multi-band STA/LTA + AIC pick around one predicted arrival.

    Returns dict(time, snr, snr_norm, snr_raw, band, deltim, degraded) —
    snr = real amplitude SNR (signal rms / pre-onset noise rms) — or
    dict(error=...) when no band produced a pick.
    """
    from obspy.signal.trigger import classic_sta_lta, aic_simple

    sr  = tr.stats.sampling_rate
    fN  = sr / 2.0
    tr0 = float(tr.stats.starttime)
    tr1 = float(tr.stats.endtime)

    t_s0 = t_pred - search_before
    t_s1 = min(t_pred + search_after, tr1)
    if t_s1 - max(t_s0, tr0) < 5.0:
        return {'error': 'search window outside trace'}

    # Slice: noise + search, one cut per phase
    t_n0 = max(tr0, t_s0 - NOISE_WIN)
    noise_avail = t_s0 - t_n0
    degraded = noise_avail < MIN_NOISE
    seg = tr.slice(UTCDateTime(t_n0), UTCDateTime(t_s1)).copy()
    if seg.stats.npts < int((LTA_LEN + 5.0) * sr):
        return {'error': 'too few samples'}
    seg.detrend('demean')

    nsta = max(1, int(STA_LEN * sr))
    nlta = max(nsta + 1, int(LTA_LEN * sr))
    seg_t0 = float(seg.stats.starttime)

    i_s0 = max(nlta, int(round((max(t_s0, tr0) - seg_t0) * sr)))
    i_s1 = seg.stats.npts - 1
    if i_s1 <= i_s0:
        return {'error': 'search window shorter than LTA warm-up'}

    best = None
    best_rej = None          # highest real SNR among bands that failed min_snr
    i_pred = (t_pred - seg_t0) * sr
    n_gap = int(round(SNR_NOISE_GAP * sr))
    n_noise = int(round(SNR_NOISE_LEN * sr))
    n_sig = int(round(SNR_SIG_LEN * sr))
    for lo, hi in BANDS:
        hi_eff = min(hi, NYQ_FRAC * fN)
        if hi_eff <= lo * 1.1:
            continue   # band collapsed against Nyquist
        b = seg.copy()
        try:
            # Causal (one-pass) filter: zerophase smears onset energy
            # BACKWARD (acausal precursor ~1/lo s), so STA/LTA and AIC
            # both picked early by band-dependent amounts.
            b.filter('bandpass', freqmin=lo, freqmax=hi_eff,
                     corners=4, zerophase=False)
            cf = classic_sta_lta(b.data.astype(np.float64), nsta, nlta)
        except Exception as e:
            print(f"  [AUTOPICK] band {lo}-{hi_eff:g} failed: {e}")
            continue

        # Noise stats: CF between LTA warm-up and search-window open
        cf_noise = cf[nlta:i_s0]
        cf_srch  = cf[i_s0:i_s1]
        if not len(cf_srch):
            continue
        if degraded or len(cf_noise) < int(10.0 * sr):
            # Fixed-threshold fallback: pseudo-normalize against threshold
            thresh = FIXED_THRESH
            med, mad = 0.0, FIXED_THRESH / k_mad
        else:
            med = float(np.median(cf_noise))
            mad = float(np.median(np.abs(cf_noise - med)))
            if mad <= 0:
                mad = max(1e-6, float(np.std(cf_noise)))
            thresh = med + k_mad * mad

        # Every run above threshold is a candidate onset (trigger = its
        # first crossing).  Each is AIC-refined and SNR-checked, and the
        # winner across ALL bands maximises SNR·exp(−|t − t_pred|/PRED_TAU):
        # the biggest CF peak in the window was often a noise burst or the
        # Lg coda maximum, while a pure nearest-onset rule let a marginal
        # noise crossing just ahead of a strong arrival win.
        above = np.flatnonzero(cf_srch >= thresh)
        if not len(above):
            continue
        brk = np.diff(above) > 1
        starts = above[np.r_[True, brk]]
        ends = above[np.r_[brk, True]]
        d = b.data.astype(np.float64)
        order = np.argsort(np.abs(starts + i_s0 - i_pred))[:MAX_RUNS]
        for k in order:
            i_trig = int(starts[k] + i_s0)
            pk = float(np.max(cf_srch[starts[k]:ends[k] + 1]))
            snr_norm = (pk - med) / mad

            # AIC (Maeda) onset refinement on this band
            i_a0 = max(0, i_trig - int(AIC_PRE * sr))
            i_a1 = min(b.stats.npts, i_trig + int(AIC_POST * sr))
            i_on = i_trig
            try:
                if i_a1 - i_a0 > 10:
                    aic  = aic_simple(d[i_a0:i_a1])
                    i_on = i_a0 + int(np.argmin(aic))
            except Exception as e:
                print(f"  [AUTOPICK] AIC refine failed, using trigger onset: {e}")

            # Real SNR: rms after the onset / rms of the noise just before
            # it, same band (the 3C ring's definition) — a CF crossing alone
            # is cleared by any transient in a quiet band.
            n1 = i_on - n_gap
            n0 = n1 - n_noise
            s1 = min(len(d), i_on + n_sig)
            if n0 < 0 or s1 - i_on < max(3, n_sig // 4):
                continue
            nrms = float(np.sqrt(np.mean(d[n0:n1] ** 2)))
            srms = float(np.sqrt(np.mean(d[i_on:s1] ** 2)))
            snr = srms / nrms if nrms > 0 else 0.0
            dt = (i_on - i_pred) / sr
            if snr < min_snr:
                if best_rej is None or snr > best_rej[0]:
                    best_rej = (snr, lo, hi_eff, dt)
                continue
            score = snr * np.exp(-abs(dt) / PRED_TAU)
            if best is None or score > best['score']:
                best = {'snr': snr, 'snr_norm': snr_norm, 'snr_raw': pk,
                        'band': (lo, hi_eff), 'i_on': i_on, 'score': score}

    if best is None:
        if best_rej is not None:
            r_, lo_, hi_, dt_ = best_rej
            return {'error': f'onset below SNR {min_snr:g} (best {r_:.1f} '
                             f'in {lo_:g}-{hi_:g} Hz at {dt_:+.1f} s)'}
        return {'error': 'no band above threshold'}

    i_on = best['i_on']
    t_pick = seg_t0 + i_on / sr
    deltim = float(np.clip(k_mad / best['snr_norm'], DELTIM_MIN, DELTIM_MAX))
    return {
        'time':     t_pick,
        'snr':      best['snr'],
        'snr_norm': best['snr_norm'],
        'snr_raw':  best['snr_raw'],
        'band':     best['band'],
        'deltim':   deltim,
        'degraded': degraded,
    }


# ── Scope dialog ───────────────────────────────────────────────────────────────

def _scope_dialog(parent, orid, sta_traces, sel_active,
                  n_origins=1, auth_counts=None, chan_ids=(), seed_origins=()):
    """Up-front scope/selection dialog. Returns
    (phases, update_own, k_mad, new_origin, all_origins, del_auths,
    search_before, search_after, chan_id, min_snr, seed_orid) or None on
    cancel — chan_id is one NET.STA.LOC.CHAN to pick on only, or None for
    all channels; seed_orid = the origin whose hypocenter drives the
    predictions (any origin in the project, default the active one)."""
    from .. import predictions as _pred
    from PySide6.QtWidgets import QGroupBox

    dlg = QDialog(parent)
    dlg.setWindowTitle("AutoPick — Scope")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    lay = QVBoxLayout(dlg)
    lay.setSpacing(8)

    # Seed origin: ANY origin in the project (1, 2, 3, 4 …) — its hypocenter
    # and time drive the predicted windows.  Default: the active origin.
    seed_list = sorted(seed_origins or [], key=lambda o: int(o['orid']))
    if not any(int(o['orid']) == int(orid) for o in seed_list):
        seed_list.insert(0, {'orid': orid, 'lat': _st.state['event_lat'],
                             'lon': _st.state['event_lon'],
                             'depth': _st.state.get('event_depth') or 0.0,
                             'time': _st.state['event_time'], 'auth': ''})
    seed_row = QWidget(); sd_lay = QHBoxLayout(seed_row)
    sd_lay.setContentsMargins(0, 0, 0, 0)
    seed_lbl = QLabel("Seed origin:")
    seed_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    seed_cb = QComboBox(); seed_cb.setFont(QFont("Courier", 12))
    for o in seed_list:
        try:
            _ts = str(UTCDateTime(float(o['time'])))[:19]
        except Exception:
            _ts = "?"
        _au = (o.get('auth') or '').strip()
        seed_cb.addItem(
            f"ORID:{int(o['orid'])}  {float(o['lat']):.3f}°, {float(o['lon']):.3f}°, "
            f"{float(o.get('depth') or 0.0):g} km  {_ts}"
            + (f"  [{_au}]" if _au else "")
            + ("  (active)" if int(o['orid']) == int(orid) else ""),
            int(o['orid']))
    seed_cb.setCurrentIndex(max(0, seed_cb.findData(int(orid))))
    seed_cb.setToolTip(
        "Origin whose hypocenter and time set the predicted arrival windows.\n"
        "Any origin in the project can seed the run; choosing one other than\n"
        "the active origin makes it the active origin first.")
    _cb_bg0 = theme.get("BG_INPUT")
    seed_cb.setStyleSheet(
        f"QComboBox {{ background:{_cb_bg0}; color:{theme.fg_for(_cb_bg0)}; "
        f"border:none; padding:3px; }}"
        f"QComboBox QAbstractItemView {{ background:{_cb_bg0}; "
        f"color:{theme.fg_for(_cb_bg0)}; }}")
    sd_lay.addWidget(seed_lbl); sd_lay.addWidget(seed_cb, 1)
    lay.addWidget(seed_row)

    # Station scope: all channels (one per station, vertical preferred) or
    # exactly one NET.STA.LOC.CHAN — e.g. IU.COLA.10.BHZ, not .00
    sta_row = QWidget(); sr_lay = QHBoxLayout(sta_row)
    sr_lay.setContentsMargins(0, 0, 0, 0)
    sta_lbl = QLabel("Stations:")
    sta_lbl.setFont(QFont("Arial", 12))
    chan_cb = QComboBox(); chan_cb.setFont(QFont("Arial", 12))
    chan_cb.addItem(f"All channels — {len(sta_traces)} sensor(s) "
                    + ("(from viewer selection)" if sel_active else "(all loaded)"),
                    None)
    for cid in chan_ids:
        chan_cb.addItem(cid, cid)
    chan_cb.setToolTip("Pick on every station (one channel each, vertical "
                       "preferred), or only on the chosen NET.STA.LOC.CHAN.")
    _cb_bg = theme.get("BG_INPUT")
    chan_cb.setStyleSheet(
        f"QComboBox {{ background:{_cb_bg}; color:{theme.fg_for(_cb_bg)}; "
        f"border:none; padding:3px; }}"
        f"QComboBox QAbstractItemView {{ background:{_cb_bg}; "
        f"color:{theme.fg_for(_cb_bg)}; }}")
    sr_lay.addWidget(sta_lbl); sr_lay.addWidget(chan_cb, 1)
    lay.addWidget(sta_row)

    note = QLabel(
        "Tip: to limit stations, cancel, select that station's trace(s)\n"
        "in the viewer, and run AutoPick again.")
    note.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    note.setFont(QFont("Arial", 11))
    lay.addWidget(note)

    _gb_style = (
        f"QGroupBox {{ border:1px solid {theme.get('ACCENT')}; "
        f"border-radius:4px; margin-top:8px; padding-top:4px; }}"
        f"QGroupBox::title {{ subcontrol-origin: margin; left:8px; "
        f"padding:0 4px; color:{theme.get('ACCENT')}; }}")

    # Scope: this origin only, or all loaded origins (multi-event bulk run)
    this_rb = QRadioButton(f"Seed origin only (ORID:{orid})")
    all_rb  = QRadioButton(f"All loaded origins ({n_origins})")
    this_rb.setChecked(True)
    if n_origins > 1:
        scope_gb = QGroupBox("Origin scope")
        scope_gb.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        scope_gb.setStyleSheet(_gb_style)
        sg_lay = QVBoxLayout(scope_gb)
        sg_lay.setContentsMargins(8, 4, 8, 6)
        sg_lay.setSpacing(2)
        all_rb.setToolTip(
            "Run the picker for every loaded (non-AutoPick) origin.\n"
            "Each origin is matched to the trace(s) whose time span\n"
            "contains its origin time, so multi-event datasets pick\n"
            "each event on its own trace.")
        for _rb in (this_rb, all_rb):
            _rb.setFont(QFont("Arial", 11))
            sg_lay.addWidget(_rb)
        lay.addWidget(scope_gb)

    # Optional pre-pass: delete existing bulletin picks by auth
    del_boxes = {}
    if auth_counts:
        del_gb = QGroupBox("Delete existing bulletin picks first")
        del_gb.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        del_gb.setStyleSheet(_gb_style)
        dg_lay = QVBoxLayout(del_gb)
        dg_lay.setContentsMargins(8, 4, 8, 6)
        dg_lay.setSpacing(2)
        for auth in sorted(auth_counts):
            n = auth_counts[auth]
            cb = QCheckBox(f"{auth}   ({n} pick{'s' if n != 1 else ''})")
            cb.setFont(QFont("Courier", 12))
            cb.setToolTip(
                f"Delete all arrivals with auth='{auth}' (and their\n"
                "assoc/amplitude rows) before picking.  Analyst (GWV)\n"
                "and AutoPick picks are never touched.")
            del_boxes[auth] = cb
            dg_lay.addWidget(cb)
        lay.addWidget(del_gb)

    lay.addWidget(QLabel("Phases:"))

    # Phase checkbox grid — seeded from enabled phase gates
    grid_w = QWidget()
    grid = QGridLayout(grid_w)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setSpacing(2)
    boxes = {}
    universe = [FIRST_P, FIRST_S] + _phase_universe()
    any_gate = _pred.any_phase_enabled()
    for i, ph in enumerate(universe):
        cb = QCheckBox(ph)
        cb.setFont(QFont("Courier", 12))
        # Seed from the phase gates; with none on, default to First P
        cb.setChecked(_pred.is_phase_enabled(ph)
                      if any_gate and ph not in (FIRST_P, FIRST_S)
                      else (not any_gate and ph == FIRST_P))
        if ph == FIRST_P:
            cb.setToolTip(
                "One pick per station: the earliest P arrival predicted at\n"
                "that distance, stored under its own name — Pg, Pn, Pb or P\n"
                "(P where it is a separate arrival, e.g. beyond ~15°).")
        elif ph == FIRST_S:
            cb.setToolTip(
                "One pick per station: the earliest S arrival predicted after\n"
                "the first P, stored under its own name — Lg (≡ Sg, the crustal\n"
                "direct S, depth-aware time), Sn, Sb, or S where S is a\n"
                "separate arrival (e.g. beyond ~15°).")
        boxes[ph] = cb
        grid.addWidget(cb, i // 4, i % 4)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(grid_w)
    scroll.setStyleSheet("QScrollArea { border:none; }")
    lay.addWidget(scroll)

    all_row = QWidget()
    ar = QHBoxLayout(all_row)
    ar.setContentsMargins(0, 0, 0, 0)
    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    for txt, val in (("All", True), ("None", False)):
        btn = QPushButton(txt)
        btn.setStyleSheet(
            f"background:{_in_bg}; color:{_in_fg}; border:none; padding:2px 10px;")
        btn.clicked.connect(
            lambda _=False, v=val: [cb.setChecked(v) for cb in boxes.values()])
        ar.addWidget(btn)
    ar.addStretch()
    lay.addWidget(all_row)

    upd_cb = QCheckBox("Update my existing AutoPick picks (otherwise skip)")
    upd_cb.setFont(QFont("Arial", 11))
    lay.addWidget(upd_cb)

    # Association target — keep bulletin pedigrees clean by default
    assoc_gb = QGroupBox("Associate picks to")
    assoc_gb.setFont(QFont("Arial", 11, QFont.Weight.Bold))
    assoc_gb.setStyleSheet(_gb_style)
    gb_lay = QVBoxLayout(assoc_gb)
    gb_lay.setContentsMargins(8, 4, 8, 6)
    gb_lay.setSpacing(2)
    new_rb = QRadioButton(
        f"New '{AUTH}' origin (same hypocenter as ORID:{orid})")
    new_rb.setToolTip(
        "Copies the loaded hypocenter into a new origin with "
        f"auth='{AUTH}' and associates the picks there — the bulletin\n"
        "origin's arrival set stays pristine for Compare Bulletins.\n"
        "Re-running converges on the same AutoPick origin.")
    cur_rb = QRadioButton(f"Current origin ORID:{orid} (mix pedigrees)")
    cur_rb.setToolTip(
        "Associates AutoPick arrivals directly to the loaded origin —\n"
        "its arrival set will then mix agency picks and AutoPick picks.")
    for _rb in (new_rb, cur_rb):
        _rb.setFont(QFont("Arial", 11))
        gb_lay.addWidget(_rb)
    new_rb.setChecked(True)
    lay.addWidget(assoc_gb)

    def _assoc_labels(_x=None):
        all_on = all_rb.isChecked()
        so = seed_cb.currentData()
        seed_cb.setEnabled(not all_on)     # bulk run seeds each origin itself
        this_rb.setText(f"Seed origin only (ORID:{so})")
        if all_on:
            new_rb.setText(f"New '{AUTH}' origin per event "
                           "(same hypocenter as each origin)")
            cur_rb.setText("Each loaded origin (mix pedigrees)")
        else:
            new_rb.setText(
                f"New '{AUTH}' origin (same hypocenter as ORID:{so})")
            cur_rb.setText(f"Seed origin ORID:{so} (mix pedigrees)")
    all_rb.toggled.connect(_assoc_labels)
    seed_cb.currentIndexChanged.connect(_assoc_labels)

    k_row = QWidget()
    kr = QHBoxLayout(k_row)
    kr.setContentsMargins(0, 0, 0, 0)
    kr.addWidget(QLabel("Detection threshold k (median + k·MAD):"))
    k_spin = QDoubleSpinBox()
    k_spin.setRange(2.0, 50.0)
    k_spin.setSingleStep(0.5)
    k_spin.setDecimals(1)
    k_spin.setValue(K_MAD_DEFAULT)
    k_spin.setStyleSheet(
        f"QDoubleSpinBox {{ background:{_in_bg}; color:{_in_fg}; "
        f"border:none; padding:2px; }}")
    kr.addWidget(k_spin)
    kr.addSpacing(12)
    kr.addWidget(QLabel("Min SNR:"))
    snr_spin = QDoubleSpinBox()
    snr_spin.setRange(1.0, 100.0)
    snr_spin.setSingleStep(0.5)
    snr_spin.setDecimals(1)
    snr_spin.setValue(MIN_SNR_DEFAULT)
    snr_spin.setStyleSheet(k_spin.styleSheet())
    snr_spin.setToolTip(
        "Real signal-to-noise ratio a pick must reach: rms of the\n"
        f"{SNR_SIG_LEN:g} s after the onset over rms of the {SNR_NOISE_LEN:g} s "
        "before it,\nsame band (as the 3C Polarization Ring).  Below this "
        "the station\ngets no pick instead of a noise burst.  Stored as "
        "arrival.snr.")
    kr.addWidget(snr_spin)
    kr.addStretch()
    lay.addWidget(k_row)

    # Search window around the predicted arrival
    _spin_style = (
        f"QDoubleSpinBox {{ background:{_in_bg}; color:{_in_fg}; "
        f"border:none; padding:2px; }}")
    sw_row = QWidget()
    swr = QHBoxLayout(sw_row)
    swr.setContentsMargins(0, 0, 0, 0)
    swr.addWidget(QLabel("Search window: prediction \u2212"))
    before_spin = QDoubleSpinBox()
    before_spin.setRange(0.0, 300.0)
    before_spin.setSingleStep(5.0)
    before_spin.setDecimals(0)
    before_spin.setSuffix(" s")
    before_spin.setValue(SEARCH_BEFORE)
    swr.addWidget(before_spin)
    swr.addWidget(QLabel("to +"))
    after_spin = QDoubleSpinBox()
    after_spin.setRange(1.0, 600.0)
    after_spin.setSingleStep(5.0)
    after_spin.setDecimals(0)
    after_spin.setSuffix(" s")
    after_spin.setValue(SEARCH_AFTER)
    swr.addWidget(after_spin)
    for _sp in (before_spin, after_spin):
        _sp.setStyleSheet(_spin_style)
        _sp.setToolTip(
            "Onset search window around the predicted arrival time.\n"
            "The onset NEAREST the prediction is picked.  Widen it when\n"
            "the origin is poor; a P window never reaches S regardless.")
    swr.addStretch()
    lay.addWidget(sw_row)

    btn_row = QWidget()
    br = QHBoxLayout(btn_row)
    br.setContentsMargins(0, 0, 0, 0)
    run_btn = QPushButton("Run")
    _ok_bg = theme.get("SUCCESS")
    run_btn.setStyleSheet(
        f"background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; "
        f"border:none; padding:4px 14px;")
    cancel_btn = QPushButton("Cancel")
    cancel_btn.setStyleSheet(
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 14px;")
    run_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    br.addStretch()
    br.addWidget(run_btn)
    br.addWidget(cancel_btn)
    lay.addWidget(btn_row)

    dlg.resize(540, 590 if (n_origins > 1 or auth_counts) else 520)
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    phases = [ph for ph, cb in boxes.items() if cb.isChecked()]
    del_auths = [a for a, cb in del_boxes.items() if cb.isChecked()]
    return (phases, upd_cb.isChecked(), float(k_spin.value()),
            new_rb.isChecked(), all_rb.isChecked(), del_auths,
            float(before_spin.value()), float(after_spin.value()),
            chan_cb.currentData(), float(snr_spin.value()),
            seed_cb.currentData())


# ── Per-origin picking core ────────────────────────────────────────────────────

def _pick_origin(db, sta_traces, phases, update_own, k_mad, target_orid,
                 stored, updated, skipped, failed, prog='', tag='',
                 search_before=SEARCH_BEFORE, search_after=SEARCH_AFTER,
                 min_snr=MIN_SNR_DEFAULT):
    """Pick all *phases* on *sta_traces* for one origin.

    The origin's hypocenter/time must already be in state (event_lat/lon/
    time/depth) — _predict_times and get_distance read from there.
    Mutates the four tally lists in place; *tag* is prepended to each
    entry's info field (used to mark the ORID in all-origins runs).
    Returns the number of picks stored+updated for this origin.
    """
    from ..plot.canvas import set_status
    from ..dsp import get_distance
    from obspy.geodetics import kilometers2degrees

    # Existing assoc arids for the target origin (avoid duplicate assocs)
    try:
        assoc_arids = {int(a['arid'])
                       for a in db.get_assocs_for_orid(target_orid)
                       if a.get('arid') is not None}
    except Exception:
        assoc_arids = set()

    from ..picks import _multi_loc_keys, arrival_chan
    from ..datasources.wfdisc_source import split_chan_loc
    from ..constants import is_pressure_chan
    _multi = _multi_loc_keys()
    n_hit = 0
    n_sta = len(sta_traces)
    for n, (_key, tr) in enumerate(sorted(sta_traces.items())):
        sta = tr.stats.station
        # Arrival chan: location packed when the station has several
        # (BHZ00 / BHZ10); existing picks are matched per sensor (location)
        chan = arrival_chan(tr, _multi)
        my_loc = split_chan_loc(chan)[1]
        set_status(f'AutoPick: {prog}{sta}.{chan}  ({n + 1}/{n_sta})…')
        QApplication.processEvents()

        d = get_distance(tr)
        if d >= 99999:
            failed.append((sta, '-', tag + 'no station coordinates'))
            continue
        preds = _predict_times(d)
        delta = kilometers2degrees(d)
        depth = float(_st.state.get("event_depth") or 0.0)

        tr0 = float(tr.stats.starttime)
        tr1 = float(tr.stats.endtime)

        # ── Which phases to pick at this station ──────────────────────
        # Pressure sensors record only pressure phases (infrasound / T) —
        # never Pg/Lg/First P on a BDF/HDF channel.
        sta_phases = phases
        if is_pressure_chan(tr.stats.channel):
            sta_phases = [p for p in phases if _pressure_phase(p)]
            if not sta_phases:
                skipped.append((sta, '-', tag + f'{tr.stats.channel}: pressure '
                                'sensor — no infrasound/T phase selected'))
                continue
        phs, preds, notes = _resolve_first(sta_phases, preds, delta, depth)
        for ph_, why_ in notes:
            skipped.append((sta, ph_, tag + why_))
        want = []
        for phase in phs:
            if preds.get(phase) is None:
                continue   # phase doesn't exist at this distance — silent
            g = _guard_phase(phase, preds, delta, depth)
            if 'skip' in g:
                skipped.append((sta, phase, tag + g['skip']))
                continue
            if g['phase'] != phase:
                skipped.append((sta, phase, tag + g['note']))
            phase, t_pred = g['phase'], g['time']
            if any(p == phase for p, _ in want):
                continue   # already wanted under this label (crossover)
            twin = _SAME_PHASE.get(phase)
            if twin and any(p == twin for p, _ in want):
                skipped.append((sta, phase, tag + f'same phase as {twin} (Lg = Sg)'))
                continue
            rivals = [preds[f] for f in _HEAD_WAVE_VS.get(phase, ()) if preds.get(f) is not None]
            if rivals and min(rivals) <= t_pred:
                skipped.append((sta, phase, tag + f'{phase} is not the first arrival at {d:.0f} km'))
                continue
            close = [p for p, t in want if abs(t - t_pred) < MERGE_PRED]
            if close:
                skipped.append((sta, phase, tag + f'predicted with {close[0]} (same onset)'))
                continue
            want.append((phase, t_pred))
        want.sort(key=lambda x: x[1])

        results = []
        for k, (phase, t_pred) in enumerate(want):
            if t_pred < tr0 - search_before or t_pred > tr1:
                skipped.append((sta, phase, tag + 'prediction outside trace'))
                continue

            # Existing-pick policy: analyst picks are never touched.
            # Only auth='GWV' (manual picks) counts as analyst — bulletin
            # picks (ISC, us, GFZ, IDC, …) must not block the picker.
            # 'Own' AutoPick picks are scoped to THIS origin's assocs:
            # in a cluster, a neighbouring event's pick can fall inside
            # the time window, and it must never be updated/re-associated
            # across ORIDs — each origin owns its own arids.
            try:
                existing = db.get_picks(
                    sta=sta, phase=phase,
                    t0=t_pred - search_before - 30.0,
                    t1=t_pred + search_after + 30.0)
            except Exception:
                existing = []
            # Same sensor only: a pick on IU.COLA.00 (BHZ00) must not block
            # or be updated by a run on .10 (BHZ10).  Single-location
            # stations: every chan splits to loc '' — unchanged behavior.
            existing = [r for r in existing
                        if split_chan_loc(str(r.get('chan') or ''))[1] == my_loc]
            analyst = [r for r in existing
                       if (r.get('auth') or '').strip() == 'GWV']
            own     = [r for r in existing
                       if (r.get('auth') or '').strip() == AUTH
                       and r.get('arid') is not None
                       and int(r['arid']) in assoc_arids]
            if analyst:
                skipped.append((sta, phase, tag + 'analyst pick exists'))
                continue
            if own and not update_own:
                skipped.append((sta, phase, tag + 'AutoPick pick exists'))
                continue

            # Search window stops halfway to the neighbouring predictions, so
            # an S/Lg window can never reach back to the P onset.
            lo, hi = t_pred - search_before, t_pred + search_after
            if k > 0:
                lo = max(lo, 0.5 * (want[k - 1][1] + t_pred))
            if k + 1 < len(want):
                hi = min(hi, 0.5 * (t_pred + want[k + 1][1]))
            lo, hi = min(lo, t_pred - MIN_HALF), max(hi, t_pred + MIN_HALF)
            # physical limits last — they override MIN_HALF: a P window
            # never reaches S, a Pg window never reaches back to Pn
            lo, hi = _hard_window(phase, t_pred, preds, delta, depth, lo, hi)
            lo, hi = _extend_window(phase, t_pred, preds, delta, depth, lo, hi)
            if hi - lo < MIN_WIN:
                skipped.append((sta, phase, tag + f'only {hi - lo:.1f} s to the '
                                f'neighbouring wave type — too close to pick '
                                f'automatically'))
                continue
            r = _pick_phase(tr, t_pred, k_mad, t_pred - lo, hi - t_pred,
                            min_snr=min_snr)
            if 'error' in r:
                skipped.append((sta, phase, tag + r['error']))
                continue
            results.append((phase, t_pred, r, own))

        # One label per onset: two picks within SAME_ONSET keep the label whose
        # prediction is closer.
        kept = []
        for item in sorted(results, key=lambda x: x[2]['time']):
            if kept and abs(item[2]['time'] - kept[-1][2]['time']) < SAME_ONSET:
                a, b = kept[-1], item
                better, worse = ((a, b) if abs(a[2]['time'] - a[1]) <= abs(b[2]['time'] - b[1])
                                 else (b, a))
                kept[-1] = better
                skipped.append((sta, worse[0], tag + f'same onset as {better[0]}'))
                continue
            kept.append(item)

        for phase, t_pred, r, own in kept:
            if not own:
                # the same onset may already be stored under ANOTHER name of
                # the same wave type (old 'P' vs First P's 'Pn', Lg vs Sg):
                # never add a second pick — Locate would count it twice
                try:
                    near = db.get_picks(sta=sta, t0=r['time'] - SAME_ONSET,
                                        t1=r['time'] + SAME_ONSET)
                except Exception:
                    near = []
                near = [x for x in near
                        if split_chan_loc(str(x.get('chan') or ''))[1] == my_loc
                        and (x.get('iphase') or '') != phase
                        and _wave_type(x.get('iphase') or '') == _wave_type(phase)]
                if near:
                    skipped.append((sta, phase, tag + f"same onset already picked "
                                    f"as {near[0].get('iphase')} "
                                    f"(arid {near[0].get('arid')})"))
                    continue
            timeres = r['time'] - t_pred
            lo, hi = r['band']
            info = (f"{tag}{lo:g}-{hi:g} Hz  snr={r['snr']:.1f}"
                    f"{' (degraded)' if r['degraded'] else ''}  "
                    f"res={timeres:+.2f}s")
            try:
                if own:   # update in place
                    arid = int(own[0]['arid'])
                    db.update_arrival_time(arid, round(r['time'], 3))
                    db.update_pick(arid,
                                   deltim=round(r['deltim'], 3),
                                   snr=round(r['snr'], 3),
                                   chan=chan)
                    db.update_detection(arid,
                                        time=round(r['time'], 3),
                                        chan=chan,
                                        filter=f"BP {lo:g}-{hi:g} Hz",
                                        snr=round(r['snr'], 3))
                    updated.append((sta, phase, info))
                else:
                    arid = db.add_pick(
                        sta=sta, chan=chan,
                        time_epoch=round(r['time'], 3),
                        phase=phase,
                        uncertainty=round(r['deltim'], 3),
                        snr=round(r['snr'], 3),
                        auth=AUTH,
                        filt=f"BP {lo:g}-{hi:g} Hz",
                        state='d',
                        loc=tr.stats.location or '')
                    stored.append((sta, phase, info))
                n_hit += 1
                if arid not in assoc_arids:
                    db.associate(arid=arid, orid=target_orid,
                                 phase=phase,
                                 sta=sta, delta=round(delta, 3),
                                 timeres=round(timeres, 3))
                    assoc_arids.add(arid)
            except Exception as e:
                failed.append((sta, phase, tag + f'DB write: {e}'))
    return n_hit


# ── Entry point ────────────────────────────────────────────────────────────────

def run_autopick():
    """AutoPick batch run: scope dialog → multi-band picker → arrival+assoc."""
    from ..plot.canvas import set_status

    db = _st._db[0]
    if db is None:
        set_status('AutoPick: no database open.')
        return
    orid = _st.state.get("orid")
    try:
        all_db_origins = db.get_origins()
    except Exception:
        all_db_origins = []
    active_ok = not (orid is None or _st.state.get("event_lat") is None
                     or _st.state.get("event_lon") is None
                     or _st.state.get("event_time") is None)
    if not active_ok:
        if not all_db_origins:
            set_status('AutoPick: load an origin first (Origin button or Set Event).')
            return
        # no active origin, but the project has some — the dialog defaults
        # to the lowest orid; nothing is activated unless the run goes ahead
        orid = int(min(all_db_origins, key=lambda o: int(o['orid']))['orid'])
    traces = _st.state.get("unique_traces", [])
    if not traces:
        set_status('AutoPick: no traces loaded.')
        return

    # Station scope: viewer selection wins, else all loaded (PSD convention).
    from ..dsp import slot_id as _slot_id
    sel = _st.state.get("selected_traces") or set()
    pool = [tr for tr in traces if _slot_id(tr) in sel] if sel else traces
    sel_active = bool(sel)

    # One trace per station — prefer the vertical channel
    # One trace per SENSOR (station + location) — vertical preferred — so
    # IU.COLA.00 and .10 are each picked (their arrivals carry BHZ00/BHZ10)
    sta_traces = {}
    for tr in pool:
        sta = (tr.stats.station, (tr.stats.location or '').strip())
        cur = sta_traces.get(sta)
        if cur is None or (str(tr.stats.channel).upper().endswith('Z')
                           and not str(cur.stats.channel).upper().endswith('Z')):
            sta_traces[sta] = tr

    # All loaded (non-AutoPick) origins — offered as bulk scope in the dialog
    try:
        origins = [o for o in db.get_origins()
                   if (o.get('auth') or '').strip() != AUTH]
    except Exception:
        origins = []

    # Bulletin pick counts by auth (everything that isn't analyst/AutoPick)
    auth_counts = {}
    try:
        for r in db.get_all_picks():
            a = (r.get('auth') or '').strip()
            if a and a not in ('GWV', AUTH):
                auth_counts[a] = auth_counts.get(a, 0) + 1
    except Exception:
        pass

    pw = _st.state.get('canvas')
    parent = pw.window() if pw is not None else None
    chan_ids = sorted({tr.id for tr in pool})
    scope = _scope_dialog(parent, orid, sta_traces, sel_active,
                          n_origins=len(origins), auth_counts=auth_counts,
                          chan_ids=chan_ids, seed_origins=all_db_origins)
    if scope is None:
        set_status('AutoPick: cancelled.')
        return
    (phases, update_own, k_mad, new_origin, all_origins, del_auths,
     search_before, search_after, chan_id, min_snr, seed_orid) = scope
    if (not all_origins and seed_orid is not None
            and (not active_ok or int(seed_orid) != int(orid))):
        # Seed from another origin: make it the active one (predictions,
        # event bar and the picker all read the active hypocenter)
        _so = next((o for o in all_db_origins
                    if int(o['orid']) == int(seed_orid)), None)
        if _so is None:
            set_status(f'AutoPick: seed ORID:{seed_orid} not found.')
            return
        from ..actions import set_event
        set_event(lat=float(_so['lat']), lon=float(_so['lon']),
                  time=float(_so['time']),
                  label=_st.state.get('event_label', ''),
                  depth=float(_so.get('depth') or 0.0), orid=int(seed_orid))
        _bar = _st._event_bar[0]
        if _bar is not None:
            _bar.refresh()
        print(f"  [AUTOPICK] seed origin ORID:{seed_orid} "
              f"(was {'ORID:' + str(orid) if active_ok else 'no active origin'})")
        orid = int(seed_orid)
    if chan_id:
        # One NET.STA.LOC.CHAN only — both single- and all-origin runs
        pool = [tr for tr in pool if tr.id == chan_id]
        # Single origin: the lane spanning the origin time (latest start =
        # the window cut for this origin, as the all-origins run does)
        _t = _st.state.get("event_time")
        _span = ([tr for tr in pool if float(tr.stats.starttime) <= float(_t)
                  <= float(tr.stats.endtime)] if _t is not None else [])
        _one = (max(_span, key=lambda tr: float(tr.stats.starttime))
                if _span else (pool[0] if pool else None))
        sta_traces = ({(_one.stats.station, (_one.stats.location or '').strip()): _one}
                      if _one is not None else {})
        print(f"  [AUTOPICK] channel scope: {chan_id} ({len(pool)} trace(s))")
    if not phases:
        set_status('AutoPick: no phases selected.')
        return

    # Optional pre-pass: bulk-delete bulletin picks by auth (confirmed)
    deleted_note = ''
    if del_auths:
        n_del = sum(auth_counts.get(a, 0) for a in del_auths)
        resp = QMessageBox.question(
            parent, 'Delete bulletin picks',
            f'Delete {n_del} pick(s) with auth '
            f'{", ".join(sorted(del_auths))}?\n\n'
            'Analyst (GWV) and AutoPick picks are untouched.',
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.Cancel)
        if resp != QMessageBox.StandardButton.Yes:
            set_status('AutoPick: cancelled.')
            return
        n_deleted = db.delete_picks_by_auth(del_auths)
        deleted_note = f' — deleted {n_deleted} bulletin pick(s)'
        print(f'  [AUTOPICK] deleted {n_deleted} bulletin pick(s) '
              f'auth={sorted(del_auths)}')

    def _cleanup_orphan(t_orid):
        """Remove a fresh AutoPick origin that ended up with no assocs."""
        try:
            if not db.get_assocs_for_orid(t_orid):
                from .metadata_dialog import _cascade_delete_by_orid
                _cascade_delete_by_orid(t_orid)
                print(f'  [AUTOPICK] removed empty AutoPick origin '
                      f'ORID:{t_orid}')
        except Exception as e:
            print(f'  [AUTOPICK] orphan cleanup: {e}')

    stored, updated, skipped, failed = [], [], [], []
    target_orid = orid
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        if not all_origins:
            # ── Single origin (original behavior) ────────────────────────
            # Association target: a same-hypocenter AutoPick origin keeps
            # the bulletin origin's arrival set pristine (add_origin dedupes
            # on lat/lon/depth/time/auth, so re-runs reuse the same orid).
            if new_origin:
                try:
                    target_orid = db.add_origin(
                        lat=float(_st.state["event_lat"]),
                        lon=float(_st.state["event_lon"]),
                        depth=float(_st.state.get("event_depth") or 0.0),
                        time_epoch=float(_st.state["event_time"]),
                        auth=AUTH, algorithm=f'copy:{orid}'[:15])
                except Exception as e:
                    set_status(
                        f'AutoPick: could not create AutoPick origin: {e}')
                    return

            print(f"  [AUTOPICK] orid={orid} target_orid={target_orid} "
                  f"stations={sorted(sta_traces)} "
                  f"phases={phases} k={k_mad:g} min_snr={min_snr:g} "
                  f"update_own={update_own} "
                  f"window=-{search_before:g}/+{search_after:g}s")

            n_hit = _pick_origin(db, sta_traces, phases, update_own, k_mad,
                                 target_orid, stored, updated, skipped,
                                 failed, search_before=search_before,
                                 search_after=search_after, min_snr=min_snr)
            if new_origin and target_orid != orid and n_hit == 0:
                _cleanup_orphan(target_orid)

            summary = (f'AutoPick: {len(stored)} picked, '
                       f'{len(updated)} updated, '
                       f'{len(skipped)} skipped, {len(failed)} failed '
                       f'({len(sta_traces)} sensor(s) × '
                       f'{len(phases)} phase(s), ORID:{target_orid}'
                       + (f' — new AutoPick origin from ORID:{orid}'
                          if target_orid != orid else '')
                       + ')' + deleted_note)
        else:
            # ── All loaded origins (multi-event bulk run) ────────────────
            # Each origin is matched to the trace(s) whose span contains
            # its origin time; hypocenter/time go through state so the
            # existing prediction/distance machinery applies per origin.
            saved = {k: _st.state.get(k) for k in
                     ('event_lat', 'event_lon', 'event_time', 'event_depth')}
            n_run = 0
            print(f"  [AUTOPICK] all-origins run: {len(origins)} origin(s), "
                  f"pool={len(pool)} trace(s), phases={phases} "
                  f"k={k_mad:g} update_own={update_own} "
                  f"new_origin={new_origin} "
                  f"window=-{search_before:g}/+{search_after:g}s")
            try:
                for i, og in enumerate(origins):
                    o_orid = int(og['orid'])
                    o_t    = float(og['time'])
                    matched = [tr for tr in pool
                               if float(tr.stats.starttime) <= o_t
                               <= float(tr.stats.endtime)]
                    # One trace per station — prefer the vertical channel,
                    # then the latest-starting window: among overlapping
                    # cluster traces that all span this origin time, the
                    # tightest window is the one cut FOR this origin, so
                    # each origin is picked on its own lane's data.
                    st_o = {}
                    for tr in matched:
                        sta = (tr.stats.station,
                               (tr.stats.location or '').strip())
                        cur = st_o.get(sta)
                        if cur is None:
                            st_o[sta] = tr
                            continue
                        tr_z  = str(tr.stats.channel).upper().endswith('Z')
                        cur_z = str(cur.stats.channel).upper().endswith('Z')
                        if tr_z != cur_z:
                            if tr_z:
                                st_o[sta] = tr
                        elif (float(tr.stats.starttime)
                                > float(cur.stats.starttime)):
                            st_o[sta] = tr
                    if not st_o:
                        skipped.append((f'ORID:{o_orid}', '-',
                                        'no trace spans origin time'))
                        continue

                    from ..actions import set_event_quiet
                    set_event_quiet(lat=float(og['lat']),
                                    lon=float(og['lon']), time=o_t,
                                    depth=float(og.get('depth') or 0.0))

                    target = o_orid
                    if new_origin:
                        try:
                            target = db.add_origin(
                                lat=float(og['lat']), lon=float(og['lon']),
                                depth=float(og.get('depth') or 0.0),
                                time_epoch=o_t, auth=AUTH,
                                algorithm=f'copy:{o_orid}'[:15])
                        except Exception as e:
                            failed.append((f'ORID:{o_orid}', '-',
                                           f'AutoPick origin: {e}'))
                            continue

                    n_hit = _pick_origin(
                        db, st_o, phases, update_own, k_mad, target,
                        stored, updated, skipped, failed,
                        prog=f'origin {i + 1}/{len(origins)}  ',
                        tag=f'ORID:{target}  ',
                        search_before=search_before,
                        search_after=search_after, min_snr=min_snr)
                    n_run += 1
                    if new_origin and target != o_orid and n_hit == 0:
                        _cleanup_orphan(target)
            finally:
                from ..actions import set_event_quiet
                set_event_quiet(lat=saved['event_lat'],
                                lon=saved['event_lon'],
                                time=saved['event_time'],
                                depth=saved['event_depth'])

            summary = (f'AutoPick (all origins): {len(stored)} picked, '
                       f'{len(updated)} updated, {len(skipped)} skipped, '
                       f'{len(failed)} failed '
                       f'({n_run}/{len(origins)} origin(s) × '
                       f'{len(phases)} phase(s))' + deleted_note)
    finally:
        QApplication.restoreOverrideCursor()

    set_status(summary)
    print(f'  [AUTOPICK] {summary}')
    for tag, rows in (('picked', stored), ('updated', updated),
                      ('skipped', skipped), ('failed', failed)):
        for sta, phase, info in rows:
            print(f'  [AUTOPICK]   {tag}: {sta:<6} {phase:<6} {info}')

    if stored or updated or deleted_note:
        # Make the AutoPick origin active so downstream work (Locate,
        # Compare Bulletins) targets it, not the bulletin origin.
        # (Single-origin mode only — in an all-origins run the active
        # origin is left untouched.)
        if not all_origins and target_orid != orid and (stored or updated):
            try:
                from ..actions import set_event
                set_event(
                    lat=float(_st.state["event_lat"]),
                    lon=float(_st.state["event_lon"]),
                    time=float(_st.state["event_time"]),
                    label=_st.state.get("event_label", ""),
                    depth=float(_st.state.get("event_depth") or 0.0),
                    orid=target_orid,
                )
                bar = _st._event_bar[0]
                if bar:
                    bar.refresh()
            except Exception as e:
                print(f'  [AUTOPICK] set active origin: {e}')
        from ..picks import load_db_picks
        load_db_picks()
        from ..signals import _sigs_ref
        _sg = _sigs_ref()
        if _sg is not None:
            _sg.arrivals_changed.emit()

    box = QMessageBox(parent)
    box.setWindowTitle('AutoPick')
    box.setText(summary)
    detail = []
    for tag, rows in (('FAILED', failed), ('SKIPPED', skipped),
                      ('UPDATED', updated), ('PICKED', stored)):
        if rows:
            detail.append(f'── {tag} ({len(rows)}) ──')
            detail.extend(f'{sta:<6} {phase:<6} {info}'
                          for sta, phase, info in rows)
            detail.append('')
    box.setDetailedText('\n'.join(detail))
    box.exec()
