# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/pol3c.py — single-station 3C P-wave polarization (back-azimuth,
apparent incidence, slowness) and the network "residual ring" fit.

Pure numpy, no GWV state — tested by tests/test_pol3c_synthetic.py.

Conventions (carried over from the 2026-08 polarization-slowness work):

  • Input is Z (positive UP), N, E — already rotated to geographic N/E with
    the sensor orientation, polarity-corrected, filtered and windowed.
  • Horizontal azimuth from the 2-component horizontal PCA (180° ambiguous);
    the ambiguity is resolved by the sign of Σ Z·R: for up-going P with
    correct Z polarity, upward motion pairs with motion AWAY from the source,
    so the resolved horizontal direction θ points away and
    back-azimuth = θ + 180.  A reversed Z (or SV energy, where up pairs with
    toward) gives a 180° flip — detectable only against a prediction (the
    ring flags |residual| > 90°), never from the window's own eigenvector.
  • Apparent incidence ī from the 3C principal eigenvector: ī = arccos|v_z|.
    Wiechert free-surface correction: ī = 2·arcsin(p·Vs) → p = sin(ī/2)/Vs.
    p > 1/Vp is physically impossible for a P wave → flagged, not used.
  • Slowness vector on the FK plane points TOWARD the source, same as GWV's
    FK (baz = atan2(Sx, Sy)): (Sx, Sy) = p·(sin baz, cos baz).
  • Rectilinearity = 1 − (λ2+λ3)/(2λ1);  F = 2λ1/(λ2+λ3) — Wagner's rank-1
    statistic (N−1)λ1/(Tr R − λ1) with N = 3 channels; for a rank-1 signal
    in white noise F ≈ 1 + SNR.

Ring fit (stations around the event at event→station azimuth φ, distance D):
    residual = observed − predicted back-azimuth
             = c + (Δx·cos φ − Δy·sin φ) / D        [radians]
  Δ = (origin you set) − (true origin), east/north km → correction arrow −Δ.
  c = network-wide orientation bias (e.g. magnetic vs true north).
  Residuals are wrapped to ±180° first; |residual| > 90° = hemisphere-flip
  candidate, excluded from the fit and flagged separately.  Weighted,
  Huber-robust least squares; "underdetermined" when too few stations, a
  large azimuth gap, or c strongly correlated with Δ (one-sided networks).
"""

import math

import numpy as np

# ── defaults ───────────────────────────────────────────────────────────────────
VS_DEFAULT   = 3.35     # km/s — Wiechert correction (validated 2026-08, Cuba)
VP_DEFAULT   = 6.0      # km/s — p ≤ 1/Vp guard
SIGMA_FLOOR  = 1.0      # deg — never claim a back-azimuth better than this
FLIP_DEG     = 90.0     # |residual| above this = hemisphere-flip candidate
OUTLIER_K    = 3.0      # |residual − fit| / σ above this = outlier
RHO_MAX      = 0.8      # |corr(c, Δ)| above this = c and shift not separable
GAP_MAX      = 180.0    # deg azimuth gap above this = one-sided network
MIN_DIST_KM  = 1.0


def wrap180(a):
    """Wrap degrees to (−180, 180]."""
    a = (np.asarray(a, dtype=float) + 180.0) % 360.0 - 180.0
    return np.where(a == -180.0, 180.0, a)


def rotate_to_ne(h1, h2, hang1, hang2):
    """Two horizontal components with azimuths hang1/hang2 (deg clockwise
    from N) → (north, east).  Exact for non-orthogonal pairs."""
    a1, a2 = np.radians(hang1), np.radians(hang2)
    det = np.cos(a1) * np.sin(a2) - np.sin(a1) * np.cos(a2)
    if abs(det) < 1e-10:
        raise ValueError("horizontal components are parallel")
    n = (np.sin(a2) * h1 - np.sin(a1) * h2) / det
    e = (-np.cos(a2) * h1 + np.cos(a1) * h2) / det
    return n, e


def _one(z, n, e, vs, vp):
    """Polarization of one window — dict or None if degenerate."""
    z = np.asarray(z, float) - np.mean(z)
    n = np.asarray(n, float) - np.mean(n)
    e = np.asarray(e, float) - np.mean(e)
    if len(z) < 5:
        return None
    # 3C covariance (order Z, N, E) → incidence, rectilinearity, F
    C = np.cov(np.vstack([z, n, e]))
    w, V = np.linalg.eigh(C)                     # ascending
    l1, l2, l3 = float(w[2]), float(w[1]), float(w[0])
    if l1 <= 0:
        return None
    v = V[:, 2]
    inc = float(np.degrees(np.arccos(min(1.0, abs(v[0])))))
    rest = max(l2 + l3, 1e-30 * l1)
    rect = float(1.0 - (l2 + l3) / (2.0 * l1))
    F = float(2.0 * l1 / rest)
    # horizontal azimuth: 2-component PCA, ambiguity resolved by Σ Z·R
    H = np.cov(np.vstack([n, e]))
    hw, hV = np.linalg.eigh(H)
    hv = hV[:, 1]                                # (n, e) of major axis
    theta = float(np.degrees(np.arctan2(hv[1], hv[0])))
    r = n * np.cos(np.radians(theta)) + e * np.sin(np.radians(theta))
    zr = float(np.dot(z, r))
    if zr < 0:                                   # up ↔ away for P
        theta += 180.0
    zr_corr = float(abs(zr) / np.sqrt(max(np.dot(z, z) * np.dot(r, r), 1e-300)))
    baz = float((theta + 180.0) % 360.0)
    p = float(np.sin(np.radians(inc) / 2.0) / vs)
    return {'cov': C.tolist(),
            'baz': baz, 'theta': float(theta % 360.0), 'inc': inc, 'p': p,
            'p_ok': bool(p <= 1.0 / vp), 'rect': rect, 'F': F,
            'zr_corr': zr_corr,
            'h_ratio': float(hw[0] / hw[1]) if hw[1] > 0 else 1.0}


def analyze_window(z, n, e, sr, vs=VS_DEFAULT, vp=VP_DEFAULT, sub_len=None,
                   band=None):
    """3C polarization of one P window (Z up, N, E; already oriented,
    polarity-corrected, filtered, cut).  *band* = (fmin, fmax) Hz of the
    filter applied — sets the number of independent samples for sigma.

    Returns dict: baz, theta, inc, p, p_ok, rect, F, zr_corr, sigma (deg,
    1-σ uncertainty of baz), sx, sy (slowness vector toward the source,
    s/km), points [(baz, p, rect), ...] for the sub-window scatter
    (display only) — or None when the window is degenerate."""
    head = _one(z, n, e, vs, vp)
    if head is None:
        return None
    npts = len(z)
    sub = int(sub_len * sr) if sub_len else max(int(0.25 * npts), int(0.3 * sr))
    sub = max(5, min(sub, npts))
    step = max(1, sub // 2)
    pts = []
    for i0 in range(0, npts - sub + 1, step):
        o = _one(z[i0:i0 + sub], n[i0:i0 + sub], e[i0:i0 + sub], vs, vp)
        if o is not None:
            pts.append((o['baz'], o['p'], o['rect']))
    # 1-σ of the PCA azimuth (Anderson 1963 large-sample result for the
    # major-axis angle of a 2-D covariance): var θ ≈ λ1λ2 / ((λ1−λ2)² n)
    # with n independent samples ≈ 2·bandwidth·duration (else npts/4).
    dur = npts / sr
    if band and band[1] > band[0]:
        n_eff = max(2.0, 2.0 * (band[1] - band[0]) * dur)
    else:
        n_eff = max(2.0, npts / 4.0)
    q = head['h_ratio']                          # λ2/λ1 (horizontal)
    if q >= 1.0:
        sigma = 90.0
    else:
        sigma = float(np.degrees(np.sqrt(q / ((1.0 - q) ** 2 * n_eff))))
    sigma = float(min(90.0, max(SIGMA_FLOOR, sigma)))
    b = np.radians(head['baz'])
    head.update(sigma=sigma, points=pts,
                sx=float(head['p'] * np.sin(b)), sy=float(head['p'] * np.cos(b)))
    return head


# ── two-signal (P + Ps) subspace back-azimuth — PROTOTYPE ─────────────────────
# On thick sediments (e.g. the Mississippi Embayment) the P arrives nearly
# vertically (weak horizontal P) and is followed within ~0.2–1.5 s by a strong
# P-to-S conversion at the sediment base (Ps), polarized horizontally along
# the RADIAL.  A window holding both is a two-signal window (Wagner's
# subspace view): the two leading eigenvectors of the 3C covariance span the
# vertical–radial plane, so the weakest (noise-subspace) eigenvector is the
# TRANSVERSE direction — its horizontal normal gives the radial axis (±180°).
# The single-signal estimator's zero-lag Σ Z·R sign test breaks here: the
# radial energy is mostly the DELAYED Ps.  The sign is taken from the P
# onset alone — Σ Z·R over the first half period (up ↔ away), before Ps
# arrives.  Ridgely 2026-12-26 (45 stations, true azimuths): axis within
# 20° at 34, onset sign right at 32/39 vs 28/39 for the whole-window test;
# a Ps-polarity sign was near chance (22/39) and a lag-search Ps
# correlation is meaningless (≈ ±0.99 at some lag for any window), so the
# Ps lag/correlation are reported for information only.
PS_LAG_MIN = 0.12     # s — Ps searched from this lag after the onset …
PS_LAG_MAX = 1.6      # s — … to this lag
TWO_SIG_RATIO = 3.0   # λ2/λ3 above this = second signal present (plane defined)


def two_signal_baz(z, n, e, sr, i_onset, band=None):
    """P + Ps subspace back-azimuth of one window (Z up, N, E; oriented,
    polarity-corrected, filtered).  *i_onset* = sample index of the P onset
    within the window.  Returns dict or None:
      baz, axis (radial axis azimuth, 0–180), n_sig (1|2), l23 (λ2/λ3),
      planarity (1 − λ3/λ2), sign_src ('Ps'|'P'), c_ps, c_p (signed
      normalized correlations), tau_ps (s), agree (bool), sigma (deg)."""
    z = np.asarray(z, float) - np.mean(z)
    n = np.asarray(n, float) - np.mean(n)
    e = np.asarray(e, float) - np.mean(e)
    npts = len(z)
    if npts < 10 or not (0 <= i_onset < npts - 3):
        return None
    C = np.cov(np.vstack([z, n, e]))
    w, V = np.linalg.eigh(C)                       # ascending
    l1, l2, l3 = float(w[2]), float(w[1]), float(w[0])
    if l1 <= 0 or l2 <= 0:
        return None
    l23 = l2 / max(l3, 1e-30 * l2)
    two = l23 >= TWO_SIG_RATIO
    v3 = V[:, 0]                                   # (z, n, e) — null direction
    hn, he = float(v3[1]), float(v3[2])
    if two and math.hypot(hn, he) > 0.2:
        # radial axis ⟂ the horizontal part of the transverse normal
        axis = math.degrees(math.atan2(hn, -he))   # (n, e) = (−he, hn)
        axis_src = 'plane'
    else:
        # one signal: horizontal major axis (same as the 1-signal method)
        hw, hV = np.linalg.eigh(np.cov(np.vstack([n, e])))
        hv = hV[:, 1]
        axis = math.degrees(math.atan2(hv[1], hv[0]))
        axis_src = 'horizontal'
    a = math.radians(axis)
    r = n * math.cos(a) + e * math.sin(a)          # radial along +axis

    fc = math.sqrt(band[0] * band[1]) if band and band[0] > 0 else 3.0
    half = max(3, int(round(0.5 / fc * sr)))       # half period of the band
    i1 = min(npts, i_onset + half)
    wz, wr = z[i_onset:i1], r[i_onset:i1]
    den = math.sqrt(max(float(np.dot(wz, wz)) * float(np.dot(wr, wr)), 1e-300))
    c_p = float(np.dot(wz, wr)) / den              # P onset: up ↔ away
    # Ps: correlate the onset wavelet on Z with R at lags PS_LAG_MIN..MAX
    c_ps, tau_ps = 0.0, None
    k0, k1 = int(round(PS_LAG_MIN * sr)), int(round(PS_LAG_MAX * sr))
    nz = math.sqrt(max(float(np.dot(wz, wz)), 1e-300))
    for k in range(k0, k1 + 1):
        j0, j1 = i_onset + k, i1 + k
        if j1 > npts:
            break
        seg = r[j0:j1]
        c = float(np.dot(wz, seg)) / (nz * math.sqrt(max(float(np.dot(seg, seg)), 1e-300)))
        if abs(c) > abs(c_ps):
            c_ps, tau_ps = c, k / sr
    sgn, src = (1.0 if c_p > 0 else -1.0), 'P onset'
    away = axis if sgn > 0 else axis + 180.0
    baz = (away + 180.0) % 360.0
    # σ of the axis: Anderson-style, with λ3/λ2 (plane) or horizontal ratio
    dur = npts / sr
    n_eff = max(2.0, 2.0 * (band[1] - band[0]) * dur) if band and band[1] > band[0] \
        else max(2.0, npts / 4.0)
    q = (1.0 / l23) if axis_src == 'plane' else min(0.999, l3 / l2)
    sigma = 90.0 if q >= 1.0 else math.degrees(math.sqrt(q / ((1.0 - q) ** 2 * n_eff)))
    return {'baz': float(baz), 'axis': float(axis % 180.0), 'axis_src': axis_src,
            'n_sig': 2 if two else 1, 'l23': float(l23),
            'planarity': float(1.0 - l3 / l2), 'sign_src': src,
            'c_ps': float(c_ps), 'c_p': float(c_p), 'tau_ps': tau_ps,
            'agree': bool((c_ps > 0) == (c_p > 0)),
            'sigma': float(min(90.0, max(SIGMA_FLOOR, sigma)))}


# ── polarization "FK": beam power on the slowness plane ────────────────────────
SMAX_DEFAULT = 0.25      # s/km — panel extent at VS_DEFAULT (P with ī ≤ 90° needs p ≤ sin45°/Vs)


def panel_smax(vs=VS_DEFAULT):
    """Slowness-panel extent for near-surface *vs*: always the same 0–90°
    incidence span (disk edge at sin45°/Vs, as at the default), so maps look
    alike at any Vs and only the slowness scale changes.  A fixed 0.25 s/km
    at sediment Vs (~0.6) covered only ī ≲ 17° — uniform, unreadable panels."""
    return SMAX_DEFAULT * VS_DEFAULT / max(float(vs), 1e-3)


def p_motion(baz, p, vs=VS_DEFAULT):
    """Unit P particle-motion vector (Z up, N, E) for a wave from
    back-azimuth *baz* (deg) with slowness *p* (s/km): up + AWAY, apparent
    incidence ī = 2·arcsin(p·Vs) (Wiechert).  None if ī would exceed 90°."""
    x = p * vs
    if x > math.sin(math.radians(45.0)):
        return None
    inc = 2.0 * math.asin(x)
    away = math.radians(baz + 180.0)
    return np.array([math.cos(inc), math.sin(inc) * math.cos(away),
                     math.sin(inc) * math.sin(away)])


def slowness_map(cov, vs=VS_DEFAULT, smax=SMAX_DEFAULT, n=61):
    """FK-style polarization power on an (Sx, Sy) grid — the slowness vector
    points TOWARD the source, like GWV's FK (baz = atan2(Sx, Sy)).

    P(s) = m(s)ᵀ C m(s) / λmax(C): how much of the window's 3C covariance C
    (order Z, N, E) projects onto the motion a P wave from that slowness
    would have (Bartlett / Wagner's P_BF).  The Z–horizontal cross term
    separates the two hemispheres (up ↔ away for P).  Cells with ī > 90°
    (p > sin45°/Vs) are physically impossible → NaN.

    Returns (power [n, n] indexed [iy, ix], axis values s/km)."""
    C = np.asarray(cov, float)
    lmax = float(np.max(np.linalg.eigvalsh(C)))
    ax = np.linspace(-smax, smax, n)
    sx, sy = np.meshgrid(ax, ax)                     # [iy, ix]
    p = np.hypot(sx, sy)
    baz = np.degrees(np.arctan2(sx, sy))
    x = p * vs
    ok = x <= math.sin(math.radians(45.0))
    inc = 2.0 * np.arcsin(np.clip(x, 0.0, 1.0))
    away = np.radians(baz + 180.0)
    m = np.stack([np.cos(inc), np.sin(inc) * np.cos(away),
                  np.sin(inc) * np.sin(away)], axis=-1)        # [iy, ix, 3]
    pw = np.einsum('...i,ij,...j->...', m, C, m) / max(lmax, 1e-300)
    pw = np.where(ok, np.clip(pw, 0.0, 1.0), np.nan)
    return pw, ax


def map_peak(pw, ax):
    """(sx, sy, baz, p) of the map maximum."""
    iy, ix = np.unravel_index(np.nanargmax(pw), pw.shape)
    sx, sy = float(ax[ix]), float(ax[iy])
    return sx, sy, float(np.degrees(np.arctan2(sx, sy)) % 360.0), float(math.hypot(sx, sy))


# ── network residual ring ──────────────────────────────────────────────────────
def azimuth_gap(az_deg):
    a = np.sort(np.asarray(az_deg, float) % 360.0)
    if len(a) < 2:
        return 360.0
    return float(max(np.max(np.diff(a)), 360.0 - a[-1] + a[0]))


def fit_ring(stations, sigma_model=0.0):
    """Fit c + (Δx cos φ − Δy sin φ)/D to back-azimuth residuals.

    *stations*: list of dicts with az (event→station deg), dist_km,
    res (observed − predicted baz, deg) and sigma (deg, statistical).
    *sigma_model* (deg) is added in quadrature to every station's sigma:
    real back-azimuths scatter several degrees from lateral structure and
    site effects that no window statistic sees — without it a 10° station
    is a "7σ outlier" and the fit follows whichever subset agrees.

    Returns dict:
      c, sc (deg); dx, dy, sdx, sdy (km, Δ = set − true origin);
      corr_x, corr_y (−Δ, the correction toward the true origin, km);
      rho_cx, rho_cy, rho_max; gap; n_used; chi2_dof;
      underdetermined (bool) + reasons [str];
      per-station lists (input order): res (wrapped), model, flag
      ('flip' | 'outlier' | 'ok'), norm ((res − model)/σ).
    """
    m = len(stations)
    az = np.array([s['az'] for s in stations], float)
    D = np.maximum(np.array([s['dist_km'] for s in stations], float), MIN_DIST_KM)
    res = wrap180([s['res'] for s in stations])
    sig = np.hypot(np.maximum(np.array([s['sigma'] for s in stations], float),
                              SIGMA_FLOOR), float(sigma_model))
    flag = np.array(['flip' if abs(r) > FLIP_DEG else 'ok' for r in res], dtype=object)
    use = flag == 'ok'
    out = {'res': res.tolist(), 'flag': flag.tolist(), 'model': [np.nan] * m,
           'norm': [np.nan] * m, 'n_used': int(use.sum()),
           'gap': azimuth_gap(az[use]) if use.any() else 360.0,
           'c': np.nan, 'sc': np.nan, 'dx': np.nan, 'dy': np.nan,
           'sdx': np.nan, 'sdy': np.nan, 'corr_x': np.nan, 'corr_y': np.nan,
           'rho_cx': np.nan, 'rho_cy': np.nan, 'rho_max': np.nan,
           'chi2_dof': np.nan, 'underdetermined': True, 'reasons': []}
    if use.sum() < 3:
        out['reasons'].append(f"only {int(use.sum())} usable station(s) — "
                              f"need ≥ 3 for c + shift")
        return out
    phi = np.radians(az)
    # model in radians: [c, Δx, Δy]
    A = np.column_stack([np.ones(m), np.cos(phi) / D, -np.sin(phi) / D])
    y = np.radians(res)
    s_r = np.radians(sig)

    def _solve(mask):
        """Huber-IRLS on *mask*; returns (x, huber weights) or None."""
        hub = np.ones(m)
        x = None
        for _ in range(30):
            w = np.where(mask, hub / s_r ** 2, 0.0)
            Aw = A * w[:, None]
            try:
                x = np.linalg.solve(A.T @ Aw, Aw.T @ y)
            except np.linalg.LinAlgError:
                return None
            zz = (y - A @ x) / s_r
            new = np.where(np.abs(zz) <= 1.5, 1.0,
                           1.5 / np.maximum(np.abs(zz), 1e-12))
            if np.allclose(new, hub, atol=1e-6):
                break
            hub = new
        return x, hub

    # stage 1: robust fit flags outliers; stage 2: refit without them so a
    # high-leverage (near) bad station cannot drag the shift.  Repeat until
    # the outlier set is stable.
    mask = use.copy()
    solved = None
    for _ in range(5):
        sol = _solve(mask)
        if sol is None:
            out['reasons'].append("geometry singular")
            return out
        x, huber = sol
        solved = mask.copy()
        norm = (y - A @ x) / s_r
        new_mask = use & (np.abs(norm) <= OUTLIER_K)
        if new_mask.sum() < 3 or np.array_equal(new_mask, mask):
            break
        mask = new_mask
    if not np.array_equal(mask, solved):
        # the loop ended on a mask update: solve once more so the flags and
        # the model come from the SAME set of stations
        sol = _solve(mask)
        if sol is None:
            out['reasons'].append("geometry singular")
            return out
        x, huber = sol
    model = A @ x
    norm = (y - model) / s_r
    flag = np.where(use & ~mask, 'outlier', flag)
    keep = flag == 'ok'
    dof = int(keep.sum()) - 3
    chi2 = float(np.sum(norm[keep] ** 2))
    chi2_dof = chi2 / dof if dof > 0 else np.nan
    w = np.where(keep, huber / s_r ** 2, 0.0)
    try:
        cov = np.linalg.inv(A.T @ (A * w[:, None]))
    except np.linalg.LinAlgError:
        out['reasons'].append("geometry singular")
        return out
    if dof > 0 and chi2_dof > 1.0:
        cov = cov * chi2_dof                     # a-posteriori scaling
    sd = np.sqrt(np.maximum(np.diag(cov), 0.0))
    rho_cx = float(cov[0, 1] / (sd[0] * sd[1])) if sd[0] * sd[1] > 0 else 1.0
    rho_cy = float(cov[0, 2] / (sd[0] * sd[2])) if sd[0] * sd[2] > 0 else 1.0
    out.update(c=float(np.degrees(x[0])), sc=float(np.degrees(sd[0])),
               dx=float(x[1]), dy=float(x[2]), sdx=float(sd[1]), sdy=float(sd[2]),
               corr_x=float(-x[1]), corr_y=float(-x[2]),
               rho_cx=rho_cx, rho_cy=rho_cy,
               rho_max=float(max(abs(rho_cx), abs(rho_cy))),
               chi2_dof=chi2_dof, cov=cov.tolist(),
               model=np.degrees(model).tolist(),
               norm=[float(v) if f != 'flip' else np.nan
                     for v, f in zip(norm, flag)],
               flag=flag.tolist(), n_used=int(keep.sum()))
    reasons = []
    if int(keep.sum()) < 4:
        reasons.append(f"{int(keep.sum())} station(s) fit 3 unknowns — "
                       f"no redundancy")
    if out['gap'] > GAP_MAX:
        reasons.append(f"azimuth gap {out['gap']:.0f}° — one-sided network")
    if out['rho_max'] > RHO_MAX:
        reasons.append(f"|corr(c, shift)| = {out['rho_max']:.2f} — "
                       f"orientation bias and origin shift not separable")
    out['underdetermined'] = bool(reasons)
    out['reasons'] = reasons
    return out
