# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/focmec.py — first-motion double-couple grid search (Qt-free).

Polarity conventions and the polarity test are FOCMEC's (Snoke), copied
from focmec_exe_sub.for (FOCINP / OKPOL / DSRIN) so results compare
one-for-one with FOCMEC runs:

  P   C / U = compression (+1)        D = dilatation (-1)
  SH  L / < = left  (+1)              R / > = right (-1)
  SV  F     = forward, away from event (+1)
      B     = backward, toward event (-1)
  (observer at the station, back to the event; emergent + - l r f b)

  Ray (x = N, y = E, z = down; takeoff 0 = straight down):
      r = ( cos az sin i,  sin az sin i, cos i)
      t = (-cos az cos i, -sin az cos i, sin i)     SV direction
      p = ( sin az,       -cos az,       0    )     SH direction
  Slip A and normal N from dip/strike/rake (A&R), then
      P  ∝ 2 (r·A)(r·N)
      SV ∝ (r·A)(t·N) + (r·N)(t·A)
      SH ∝ (r·A)(p·N) + (r·N)(p·A)
  An observation is an error when  polarity × amplitude <= 0.

Search: strike 0–355°, dip 5–90°, rake −180–175° (default 5° steps).  All
mechanisms with the minimum number of errors are "acceptable"; the reported
solution is the acceptable one closest to the mean of the acceptable set
(P and T axes), and the uncertainty is the largest deviation.
"""

import numpy as np

_P_SENSE  = {'C': 1, 'U': 1, '+': 1, 'D': -1, '-': -1}
_SH_SENSE = {'L': 1, '<': 1, 'l': 1, 'R': -1, '>': -1, 'r': -1}
_SV_SENSE = {'F': 1, 'f': 1, 'B': -1, 'b': -1}
EMERGENT  = set('+-lrfb')


# First-motion choices offered on picks: (FOCMEC character, menu label).
SENSE_CHOICES = [
    ('',  '—  none'),
    ('C', 'C  P up (compression)'),
    ('D', 'D  P down (dilatation)'),
    ('+', '+  P up, emergent'),
    ('-', '−  P down, emergent'),
    ('L', 'L  SH left'),
    ('R', 'R  SH right'),
    ('l', 'l  SH left, emergent'),
    ('r', 'r  SH right, emergent'),
    ('F', 'F  SV forward (away)'),
    ('B', 'B  SV backward (toward)'),
    ('f', 'f  SV forward, emergent'),
    ('b', 'b  SV backward, emergent'),
]
# Pick-label marker.  P: ↑/↓ impulsive, +/− emergent.  S: + / − by what the
# rotated trace does at the onset — R (SH on T) and F (SV on R) go up → +,
# L and B go down → − (same grouping as the First Motion strip markers);
# emergent S shares the sign.  Display only: the stored FOCMEC character
# (and arrival.fm) still says L/R/F/B.
_LABEL_SUFFIX = {'C': '↑', 'U': '↑', 'D': '↓', '+': '+', '-': '−',
                 'R': '+', 'r': '+', '>': '+', 'F': '+', 'f': '+',
                 'L': '−', 'l': '−', '<': '−', 'B': '−', 'b': '−'}


_P_CODES = ('C', 'D', '+', '-')
_S_CODES = ('L', 'R', 'l', 'r', 'F', 'B', 'f', 'b')


def allowed_senses(phase, chan='', has_horizontals=True):
    """First-motion codes that can be read for a pick (always includes ''):
    P-type phase on a vertical (or channel-less bulletin) pick → C D + −;
    S-type phase → SH (L R l r) + SV (F B f b), both read on the station's
    rotated horizontals, so only when it has them; anything else
    (infrasound, Rg, T, …) or a pressure channel → none only."""
    ph = (phase or '').strip()
    base = (chan or '').strip()[:3].upper()
    if len(base) >= 2 and base[1] == 'D':            # pressure sensor
        return ('',)
    first = ph[:1]
    if first in ('P', 'p'):
        vertical = (not base or base in ('-',) or base[-1:] == 'Z')
        return ('',) + _P_CODES if vertical else ('',)
    if first in ('S', 's') or ph in ('Lg', 'Sg', 'Sn', 'Sb'):
        return ('',) + _S_CODES if has_horizontals else ('',)
    return ('',)


def sense_to_fm(sense) -> str:
    """FOCMEC character → CSS arrival.fm (2 chars).  P uses CSS 'c.'/'d.';
    emergent P and S senses keep their FOCMEC character.  None → '-'."""
    s = (sense or '').strip()[:1]
    if not s or parse_sense(s) is None:
        return '-'
    return {'C': 'c.', 'D': 'd.'}.get(s, s + '.')


def fm_to_sense(fm):
    """CSS arrival.fm → FOCMEC character, or None.  Accepts bulletin CSS
    codes (c/d first character, 'u' as up) as well as GWV's own."""
    s = (fm or '').strip()[:1]
    if not s or s in '.-' and len((fm or '').strip()) < 2:
        return None
    if s in 'cCuU':
        return 'C'
    if s in 'dD':
        return 'D'
    return s if parse_sense(s) else None


def label_suffix(sense) -> str:
    """Short marker appended to a pick label (↑ ↓ + − or the S letter)."""
    s = (sense or '').strip()[:1]
    return _LABEL_SUFFIX.get(s, s) if s and parse_sense(s) else ''


def parse_sense(sense: str):
    """FOCMEC sense character → (wave 'P'|'SH'|'SV', +1/-1, emergent)."""
    s = (sense or '').strip()[:1]
    for wave, table in (('P', _P_SENSE), ('SH', _SH_SENSE), ('SV', _SV_SENSE)):
        if s in table:
            return wave, table[s], s in EMERGENT
    return None


def _vectors(strike, dip, rake):
    """Slip A and normal N (x=N, y=E, z=down) — FOCMEC DSRIN / A&R."""
    st, dp, rk = np.radians(strike), np.radians(dip), np.radians(rake)
    A = np.stack([np.cos(rk) * np.cos(st) + np.sin(rk) * np.cos(dp) * np.sin(st),
                  np.cos(rk) * np.sin(st) - np.sin(rk) * np.cos(dp) * np.cos(st),
                  -np.sin(rk) * np.sin(dp)], axis=-1)
    N = np.stack([-np.sin(st) * np.sin(dp),
                  np.cos(st) * np.sin(dp),
                  -np.cos(dp) * np.ones_like(st)], axis=-1)
    return A, N


def _ray_vectors(az, toa):
    a, i = np.radians(az), np.radians(toa)
    r = np.stack([np.cos(a) * np.sin(i), np.sin(a) * np.sin(i), np.cos(i)], -1)
    t = np.stack([-np.cos(a) * np.cos(i), -np.sin(a) * np.cos(i), np.sin(i)], -1)
    p = np.stack([np.sin(a), -np.cos(a), np.zeros_like(a)], -1)
    return r, t, p


def radiation(strike, dip, rake, az, toa, wave='P'):
    """Signed radiation (FOCMEC sign convention) — scalar or broadcast."""
    A, N = _vectors(np.asarray(strike, float), np.asarray(dip, float),
                    np.asarray(rake, float))
    r, t, p = _ray_vectors(np.asarray(az, float), np.asarray(toa, float))
    rA, rN = (r * A).sum(-1), (r * N).sum(-1)
    if wave == 'P':
        return 2.0 * rA * rN
    q = t if wave == 'SV' else p
    return rA * (q * N).sum(-1) + rN * (q * A).sum(-1)


def predicted_sense(strike, dip, rake, az, toa, wave='P'):
    """FOCMEC character the mechanism predicts at (az, toa)."""
    v = float(radiation(strike, dip, rake, az, toa, wave))
    return {'P': 'C' if v > 0 else 'D',
            'SH': 'L' if v > 0 else 'R',
            'SV': 'F' if v > 0 else 'B'}[wave]


def pt_axes(strike, dip, rake):
    """P and T axis unit vectors (x=N, y=E, z=down), FOCMEC DSRIN."""
    A, N = _vectors(np.asarray(strike, float), np.asarray(dip, float),
                    np.asarray(rake, float))
    s = np.sqrt(0.5)
    return s * (A - N), s * (A + N)


def auxiliary_plane(strike, dip, rake):
    """The second nodal plane (strike, dip, rake) — FOCMEC AN2DSR(N, A)."""
    A, N = _vectors(float(strike), float(dip), float(rake))
    return _an2dsr(N, A)


def _an2dsr(a, n):
    """Plane with normal *n* and slip *a* → (strike, dip, rake) degrees."""
    a, n = np.asarray(a, float), np.asarray(n, float)
    if n[2] > 0:                       # normal must point up (z down)
        a, n = -a, -n
    strike = np.degrees(np.arctan2(-n[0], n[1])) % 360.0
    dip = np.degrees(np.arccos(np.clip(-n[2], -1, 1)))
    st = np.radians(strike)
    rake = np.degrees(np.arctan2(-a[2] / max(np.sin(np.radians(dip)), 1e-9),
                                 a[0] * np.cos(st) + a[1] * np.sin(st)))
    return float(strike), float(dip), float(rake)


def _axis_angle(u, v):
    """Angle (deg) between two axes, ignoring sign."""
    return np.degrees(np.arccos(np.clip(np.abs((u * v).sum(-1)), 0.0, 1.0)))


# FPFIT (Reasenberg & Oppenheimer 1985) quality weights from its default
# assumed error rates 0.01 / 0.02 / 0.05 / 0.10 for weight codes 0–3:
# weight = 1/sqrt(e − e²) − 2   (fpfit.for, "convert estimated error rates")
FPFIT_ERATES = (0.01, 0.02, 0.05, 0.10)


def _fpfit_weight(code):
    try:
        e = FPFIT_ERATES[int(code)]
    except (ValueError, IndexError, TypeError):
        return 0.0
    return 29.6386 if e < 0.001 else 1.0 / np.sqrt(e - e * e) - 2.0


def grid_search(obs, step=5.0, include_emergent=True, weighted=False,
                criterion='focmec', amp_weight=True):
    """
    obs: list of dicts {sta, az, toa, sense} (FOCMEC sense characters);
    optional 'w' = HYPOINVERSE/FPFIT quality code 0–3 (criterion='fpfit').

    criterion='focmec' — count polarity errors; reported solution is the
        acceptable one closest to the mean of the acceptable set.
    criterion='fpfit'  — P polarities only; minimize FPFIT's weighted misfit
        Σ|p_obs − p_pred|·w·√|A| / Σ w·√|A|  (amp_weight=False drops √|A|);
        reported solution is the single minimum (ties → largest Σ w·√|A|).

    Returns dict with best (strike, dip, rake), auxiliary plane, n_errors,
    error stations, acceptable count, P/T axes and max deviation, or None.
    """
    rows = []
    for o in obs:
        ps = parse_sense(o.get('sense'))
        if ps is None:
            continue
        wave, pol, emergent = ps
        if emergent and not include_emergent:
            continue
        if criterion == 'fpfit' and wave != 'P':
            continue
        rows.append((o.get('sta', ''), float(o['az']), float(o['toa']), wave, pol,
                     _fpfit_weight(o.get('w', 0))))
    if len(rows) < 3:
        return None

    st = np.arange(0.0, 360.0, step)
    dp = np.arange(step, 90.0 + 1e-6, step)
    rk = np.arange(-180.0, 180.0, step)
    S, D, R = np.meshgrid(st, dp, rk, indexing='ij')
    S, D, R = S.ravel(), D.ravel(), R.ravel()

    az  = np.array([r[1] for r in rows]); toa = np.array([r[2] for r in rows])
    pol = np.array([r[4] for r in rows], float)
    wav = np.array([r[3] for r in rows])
    wq  = np.array([r[5] for r in rows], float)[None, :]
    rays = _ray_vectors(az, toa)                              # (K, 3) ×3

    # The (grid × observation) matrices are built in blocks: at a 1° grid
    # with ~70 polarities one full matrix is ~6 GB (several were held at
    # once — an 8 GB laptop swapped for minutes).  Only per-grid scores are
    # kept; the chosen point's error list is recomputed for that row alone.
    M, K = len(S), len(rows)
    blk = max(1000, int(_GRID_BLOCK_ELEMS // max(K, 1)))
    score = np.empty(M)
    bot = np.empty(M) if criterion == 'fpfit' else None
    for i0 in range(0, M, blk):
        i1 = min(M, i0 + blk)
        sc, bt, _ = _misfit_block(S[i0:i1], D[i0:i1], R[i0:i1], rays, wav, pol,
                                  wq, criterion, weighted, amp_weight)
        score[i0:i1] = sc
        if bot is not None:
            bot[i0:i1] = bt

    def _bad_row(j):
        return _misfit_block(S[j:j + 1], D[j:j + 1], R[j:j + 1], rays, wav, pol,
                             wq, criterion, weighted, amp_weight)[2][0]

    if criterion == 'fpfit':
        best_score = score.min()
        ok = np.flatnonzero(score <= best_score + 1e-6)
        j = ok[int(np.argmax(bot[ok]))]
        return _result(rows, S, D, R, _bad_row(j), ok, j, best_score, step)
    best_score = score.min()
    ok = np.flatnonzero(score <= best_score + 1e-9)

    # Mean of the acceptable set via P and T axes (sign-aligned to the first)
    Pax, Tax = pt_axes(S[ok], D[ok], R[ok])
    def _mean_axis(V):
        ref = V[0]
        V = np.where(((V * ref).sum(-1) < 0)[:, None], -V, V)
        m = V.sum(0)
        return m / np.linalg.norm(m)
    Pm, Tm = _mean_axis(Pax), _mean_axis(Tax)
    dev = np.maximum(_axis_angle(Pax, Pm), _axis_angle(Tax, Tm))
    j = ok[int(np.argmin(dev))]
    return _result(rows, S, D, R, _bad_row(j), ok, j, best_score, step)


_GRID_BLOCK_ELEMS = 4_000_000   # grid points × observations per block (~32 MB/array)


def _misfit_block(S, D, R, rays, wav, pol, wq, criterion, weighted, amp_weight):
    """Misfit for a block of grid points → (score (B,), bot (B,) or None,
    bad (B, K) bool).  Same arithmetic as the former one-shot grid."""
    rv, tv, pv = rays
    A, N = _vectors(S, D, R)                                  # (B, 3)
    rA, rN = A @ rv.T, N @ rv.T                               # (B, K)
    amp = 2.0 * rA * rN
    for wave, q in (('SV', tv), ('SH', pv)):
        k = wav == wave
        if k.any():
            amp[:, k] = rA[:, k] * (N @ q[k].T) + rN[:, k] * (A @ q[k].T)
    test = amp * pol[None, :]
    bad = test <= 0.0
    if criterion == 'fpfit':
        wt = wq * (np.sqrt(np.abs(amp)) if amp_weight else np.ones_like(amp))
        bot = wt.sum(1)
        return np.where(bad, wt, 0.0).sum(1) / np.maximum(bot, 1e-12), bot, bad
    score = (np.where(bad, np.abs(test), 0.0).sum(1) if weighted
             else bad.sum(1).astype(float))
    return score, None, bad


def _result(rows, S, D, R, bad_j, ok, j, best_score, step):
    """Package the chosen grid point *j* (bad_j = its per-observation error
    flags) and its acceptable set *ok*."""
    Pax, Tax = pt_axes(S[ok], D[ok], R[ok])
    Pj, Tj = pt_axes(S[j], D[j], R[j])
    dev = np.maximum(_axis_angle(Pax, Pj), _axis_angle(Tax, Tj))
    bs, bd, br = float(S[j]), float(D[j]), float(R[j])
    errs = [rows[k][0] + f" ({rows[k][3]})" for k in np.flatnonzero(bad_j)]
    return {
        'strike': bs, 'dip': bd, 'rake': br,
        'plane2': auxiliary_plane(bs, bd, br),
        'n_obs': len(rows), 'n_errors': int(bad_j.sum()),
        'score': float(best_score), 'error_stations': errs,
        'n_acceptable': int(len(ok)),
        'max_axis_dev': float(dev.max()),
        'P_axis': _trend_plunge(Pj), 'T_axis': _trend_plunge(Tj),
        'step': step,
    }


def _trend_plunge(v):
    v = np.asarray(v, float)
    if v[2] < 0:
        v = -v
    trend = np.degrees(np.arctan2(v[1], v[0])) % 360.0
    plunge = np.degrees(np.arcsin(np.clip(v[2], -1, 1)))
    return float(trend), float(plunge)


def mechanism_difference(m1, m2):
    """Kagan-style minimum rotation angle (deg) between two double couples."""
    def frame(s, d, r):
        A, N = _vectors(float(s), float(d), float(r))
        P, T = (A - N) * np.sqrt(0.5), (A + N) * np.sqrt(0.5)
        return np.column_stack([T, P, np.cross(T, P)])
    F1, F2 = frame(*m1), frame(*m2)
    best = 180.0
    for sx, sy in ((1, 1), (-1, -1), (1, -1), (-1, 1)):
        S = np.diag([sx, sy, sx * sy])
        Rm = F2 @ S @ F1.T
        c = np.clip((np.trace(Rm) - 1.0) / 2.0, -1.0, 1.0)
        best = min(best, float(np.degrees(np.arccos(c))))
    return best


def write_focmec_input(obs, path, comment="GWV first-motion export"):
    """FOCMEC polarity input: FORMAT(A4,2F8.2,A1)."""
    with open(path, 'w') as f:
        f.write(comment[:80] + "\n")
        for o in obs:
            f.write(f"{o['sta'][:4]:<4s}{o['az']:8.2f}{o['toa']:8.2f}{o['sense'][:1]}\n")
        f.write("\n")


def read_focmec_input(path):
    """Read polarity lines from a FOCMEC input file (ratios are skipped)."""
    out = []
    with open(path) as f:
        lines = f.read().splitlines()[1:]
    for ln in lines:
        if not ln.strip():
            break
        try:
            sta, az, toa, sense = ln[0:4].strip(), float(ln[4:12]), float(ln[12:20]), ln[20:21]
        except (ValueError, IndexError):
            continue
        # Amplitude-ratio lines carry RATLOG (F8.4) right after the key; older
        # FOCMEC versions used 'R' for SV/P ratios, so skip any line with a
        # number there rather than read it as an SH-right polarity.
        try:
            float(ln[21:29])
            continue
        except ValueError:
            pass
        if parse_sense(sense):
            out.append({'sta': sta, 'az': az, 'toa': toa, 'sense': sense})
    return out
